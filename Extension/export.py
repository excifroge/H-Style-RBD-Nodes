# SPDX-License-Identifier: GPL-3.0-or-later
"""Exports of a baked object: Alembic, bone-driven FBX, and rigid-body VAT.

FBX and VAT are written from the transform cache itself, in the world frame of the bake
(where the object stood when it was simulated) and at the baked frame rate. They ignore the
Retime settings of the playback modifier. Alembic exports what the viewport shows.
"""
import json
import os

import bpy
import numpy as np
from mathutils import Matrix, Quaternion, Vector

from . import graph, nodes_rbd, sim
from .nodekit import find_group

VAT_SCHEMA = "hrbd_vat_1"
# The shader and the scripts that read a VAT export in Unity are not part of the extension (an extension
# holds Python only): they are in the Unity folder of the project's repository. A fork puts its own address here.
REPOSITORY_URL = "https://github.com/excifroge/H-Style-RBD-Nodes"
UNITY_FILES_URL = REPOSITORY_URL + "/tree/main/Unity"

# Blender (right-handed, Z up) -> Unity (left-handed, Y up) for a mesh exported through FBX
# with "Apply Transform": unity = (-x, z, -y).
BASIS = {
    "UNITY": np.array([[-1.0, 0.0, 0.0], [0.0, 0.0, 1.0], [0.0, -1.0, 0.0]], np.float32),
    "BLENDER": np.eye(3, dtype=np.float32),
}


def _require_bake(ob):
    data = sim.read_cache(ob)
    if data is None:
        raise RuntimeError("Nothing is baked on this object (or the bake is incomplete). Bake the simulation first.")
    return data


COLOR_ATTRIBUTE = "RBD"


def piece_shader_data(pos, quat, pivots, fps, origin=None):
    """Per-piece values for shader-driven effects, each in 0..1:
    random, time the piece starts to move or turn (as a fraction of the bake), distance from the impact point."""
    f, n = pos.shape[:2]
    rnd = np.random.default_rng(12345).random(n)
    if f < 2:
        start = np.ones(n)                      # a single frame: nothing ever moves
    else:
        speed = np.linalg.norm(np.diff(pos, axis=0), axis=-1) * fps                          # m/s, [F-1, N]
        turn = 2.0 * np.arccos(np.clip(np.abs(np.sum(quat[1:] * quat[:-1], axis=-1)), 0.0, 1.0)) * fps   # rad/s
        moving = (speed > 0.05) | (turn > 0.2)
        first = np.where(moving.any(0), moving.argmax(0) + 1, f - 1)   # frame index the motion shows in
        start = first / (f - 1)
    origin = pivots.mean(0) if origin is None else np.asarray(origin, np.float32)
    dist = np.linalg.norm(pivots - origin, axis=1)
    dist = dist / max(float(dist.max()), 1e-9)
    return np.stack([rnd, start, dist], axis=1).astype(np.float32)


class Merged:
    """The bake with every set of pieces that stays together through all of it treated as one piece
    (and everything that never moves as one more): fewer bones or texture columns. The cut faces
    between merged pieces can never be seen and are dropped from the exported mesh.

    Like the H-Style clean-up before a destruction goes to a game engine.
    `limit` (metres) is how far any point of a merged piece may end up from where the simulation had
    it. Glue flexes a little under load, so with a very small limit hardly anything merges."""

    def __init__(self, ob, limit=0.01):
        pos, quat, pivots, self.start = _require_bake(ob)
        em = sim.rest_pieces(ob)[0]
        radius = np.zeros(len(pivots))
        np.maximum.at(radius, em.piece, np.linalg.norm(em.co - pivots[em.piece], axis=1))
        self.limit = max(float(limit), 1e-6)
        self.group, self.count, static, rep = sim.unbroken_groups(pos, quat, pivots, sim.read_contacts(ob), radius, self.limit)
        self.source_count = len(pivots)
        self.pos, self.quat, self.pivots = pos[:, rep].copy(), quat[:, rep].copy(), pivots[rep].copy()
        if static >= 0:
            self.pos[:, static] = self.pivots[static]          # exactly still: no resting jitter
            self.quat[:, static] = (1.0, 0.0, 0.0, 0.0)
        self.hidden = self._hidden_faces(em)

    def _hidden_faces(self, em):
        """Per polygon of the frozen pieces: is it a cut face between two pieces of the same group?
        Such a face has every corner in common with one other piece (the one on its other side)."""
        co = em.proxy_co
        span = float(np.linalg.norm(co.max(0) - co.min(0))) or 1.0
        h = max(span * 2e-4, 1e-6)
        piece = em.piece.tolist()
        keys, at = [], []
        for shift in (0.0, 0.5):                    # two half-offset grids, as in sim.adjacency()
            key = [tuple(k) for k in np.floor(co / h + shift).astype(np.int64).tolist()]
            here = {}
            for k, p in zip(key, piece):
                here.setdefault(k, set()).add(p)
            keys.append(key)
            at.append(here)
        group = self.group.tolist()
        loop_vert = em.loop_vert.tolist()
        starts = np.append(0, np.cumsum(em.loop_total)).tolist()
        hidden = np.zeros(len(em.loop_total), bool)
        for f in np.flatnonzero(em.inside).tolist():
            verts = loop_vert[starts[f]:starts[f + 1]]
            own = piece[verts[0]]
            common = None
            for v in verts:
                near = at[0][keys[0][v]] | at[1][keys[1][v]]
                common = set(near) if common is None else common & near
                if len(common) < 2:
                    break
            hidden[f] = any(p != own and group[p] == group[own] for p in common)
        return hidden

    def apply(self, me):
        """Turn a copy of the frozen pieces into the merged mesh: piece ids become group ids, hidden faces go."""
        ids = np.zeros(len(me.vertices), np.int32)
        me.attributes["piece_id"].data.foreach_get("value", ids)
        me.attributes["piece_id"].data.foreach_set("value", self.group[ids])
        _delete_faces(me, self.hidden)


def _delete_faces(me, which):
    """Remove the faces where `which` (bool per face) is true. Face attributes of the others stay with them."""
    if not which.any():
        return
    import bmesh
    bm = bmesh.new()
    bm.from_mesh(me)
    bm.faces.ensure_lookup_table()
    bmesh.ops.delete(bm, geom=[bm.faces[i] for i in np.flatnonzero(which).tolist()], context="FACES")
    bm.to_mesh(me)
    bm.free()


def _face_ints(me, name):
    values = np.zeros(len(me.polygons), np.int32)
    me.attributes[name].data.foreach_get("value", values)
    return values


# ------------------------------------------------------------------ cut faces shown when they open (FBX, VAT)
# RBD Disconnected Faces (Delete Connected) hides a cut face until its crack opens, in the viewport and in
# Alembic, by deleting it frame by frame. FBX and VAT carry one mesh for the whole clip, so there the frame each
# face opens on is worked out at export time and handed to the engine: FBX as a bone per group of such faces,
# scaled from 0 to 1 on that frame; VAT in the lookup UV, read by the shader.
REVEAL_ATTRIBUTE = "hrbd_opens"
PAIRING = (nodes_rbd.ATTR_CONNECTED, nodes_rbd.ATTR_CONNECTED_PIECE, nodes_rbd.ATTR_CONNECTED_DIST,
           nodes_rbd.ATTR_CONNECTED_CENTRE, nodes_rbd.ATTR_CONNECTED_TARGET)


def disconnected_nodes(ob):
    """[(modifier, node)] of the RBD Disconnected Faces nodes placed directly in the object's modifier trees."""
    return graph.sites(ob, nodes_rbd.KIND_DISCONNECTED_FACES)


def reveal_node(ob):
    """The RBD Disconnected Faces node that hides the uncracked cut faces in the viewport (Mode Delete Connected),
    or None. Like the solver node, it is only found directly in the node tree of a modifier."""
    for mod, node in disconnected_nodes(ob):
        mode = node.inputs["Mode"]
        if mod.show_viewport and not mode.is_linked and mode.default_value == "Delete Connected":
            return node
    return None


def has_pairing(ob):
    """Whether the bake carries what RBD Connected Faces writes (it was placed before the solver at bake time)."""
    info = sim.cache_info(ob)
    return info is not None and all(name in info[1].data.attributes for name in PAIRING)


def wants_reveal(ob):
    """The default of the exports: do what the viewport does."""
    return reveal_node(ob) is not None and has_pairing(ob)


class Reveal:
    """When each cut face of the frozen pieces is first apart, as RBD Disconnected Faces sees it.

    The node itself decides: it runs, in Create Attribute mode, on a copy of the frozen pieces that is moved to
    each baked frame in turn, with the Distance Threshold of the object's own node (2 mm without one). Its
    Selection input is not used: every paired face counts.
    `opens[face]`: 0 = shown from the start (not paired, or apart on the first frame); k = hidden before cache
    frame k; `frames` = never apart in the bake, so never seen.

    A face is shown from the first frame it is apart on and stays shown after. With glue, a few faces part by a
    hair more than the threshold and close again (4 of 358 on the glass test); the viewport hides them again,
    the export does not: a crack in glass does not heal, and a face that blinks in a game reads as a flicker.
    `reclosed` counts those faces."""

    def __init__(self, context, ob, threshold=None):
        cache, rest, n, f, start, fps = sim.cache_info(ob)
        pos, quat, pivots, _ = sim.read_cache(ob)
        if threshold is None:
            node = reveal_node(ob) or next((nd for _, nd in disconnected_nodes(ob)), None)
            sock = node.inputs["Distance Threshold"] if node is not None else None
            threshold = sock.default_value if sock is not None and not sock.is_linked else nodes_rbd.DISTANCE_THRESHOLD
        self.threshold, self.frames = float(threshold), f
        had_group = find_group(nodes_rbd.KIND_DISCONNECTED_FACES) is not None
        me = rest.data.copy()
        tree = tmp = None
        try:
            tree = bpy.data.node_groups.new("hrbd reveal", "GeometryNodeTree")
            tree.interface.new_socket("Geometry", in_out="INPUT", socket_type="NodeSocketGeometry")
            tree.interface.new_socket("Geometry", in_out="OUTPUT", socket_type="NodeSocketGeometry")
            gin, gout = tree.nodes.new("NodeGroupInput"), tree.nodes.new("NodeGroupOutput")
            df = tree.nodes.new("GeometryNodeGroup")
            df.node_tree = nodes_rbd.disconnected_faces()
            df.inputs["Mode"].default_value = "Create Attribute"
            df.inputs["Distance Threshold"].default_value = self.threshold
            df.inputs["Disconnected Attribute"].default_value = REVEAL_ATTRIBUTE
            tree.links.new(gin.outputs[0], df.inputs["Geometry"])
            tree.links.new(df.outputs["Geometry"], gout.inputs[0])
            tmp = bpy.data.objects.new("hrbd reveal", me)
            context.scene.collection.objects.link(tmp)
            tmp.modifiers.new("reveal", "NODES").node_group = tree

            co = np.empty(len(me.vertices) * 3, np.float64)
            me.vertices.foreach_get("co", co)
            piece = np.zeros(len(me.vertices), np.int32)
            me.attributes["piece_id"].data.foreach_get("value", piece)
            piece = np.clip(piece, 0, n - 1)
            m = np.array(cache.matrix_world, np.float64)
            m_inv = np.linalg.inv(m)
            world = co.reshape(-1, 3) @ m[:3, :3].T + m[:3, 3]
            paired_corner = np.zeros(len(me.loops), bool)
            me.attributes[nodes_rbd.ATTR_CONNECTED].data.foreach_get("value", paired_corner)
            nf = len(me.polygons)
            starts = np.empty(nf, np.int32)
            me.polygons.foreach_get("loop_start", starts)
            self.paired = np.logical_and.reduceat(paired_corner, starts) if nf else np.zeros(0, bool)
            apart = np.zeros((f, nf), bool)
            got = np.zeros(nf, bool)
            for k in range(f):
                # where playback puts the frozen pieces on cache frame k (nodes_playback), in the object's space
                moved = pos[k][piece] + sim._rotate(quat[k][piece], world - pivots[piece])
                local = moved @ m_inv[:3, :3].T + m_inv[:3, 3]
                me.vertices.foreach_set("co", local.astype(np.float32).reshape(-1))
                me.update()
                ev = tmp.evaluated_get(context.evaluated_depsgraph_get())
                attr = ev.data.attributes.get(REVEAL_ATTRIBUTE)
                if attr is None or len(ev.data.polygons) != nf:
                    raise RuntimeError("RBD Disconnected Faces could not compare the frozen pieces. Bake again")
                attr.data.foreach_get("value", got)
                apart[k] = got
        finally:
            if tmp is not None:
                bpy.data.objects.remove(tmp)
            if me.users == 0:
                bpy.data.meshes.remove(me)
            if tree is not None:
                bpy.data.node_groups.remove(tree)
            group = find_group(nodes_rbd.KIND_DISCONNECTED_FACES)
            if not had_group and group is not None and group.users == 0:
                bpy.data.node_groups.remove(group)
        ever = apart.any(0)
        self.opens = np.where(self.paired, np.where(ever, apart.argmax(0), f), 0).astype(np.int32)
        self.reclosed = int((self.paired & (apart[:-1] & ~apart[1:]).any(0)).sum()) if f > 1 else 0

    def summary(self):
        late = (self.opens > 0) & (self.opens < self.frames)
        return {"paired_faces": int(self.paired.sum()), "faces_shown_when_they_open": int(late.sum()),
                "faces_never_open": int((self.opens >= self.frames).sum()), "faces_that_close_again": self.reclosed,
                "distance_threshold": self.threshold}


def _reveal(context, ob, reveal):
    """Reveal for an export: `reveal` None follows the viewport (wants_reveal), True asks for it, False does not.
    None when there is nothing to reveal (no RBD Connected Faces data in the bake)."""
    if reveal is None:
        reveal = wants_reveal(ob)
    if not reveal or not has_pairing(ob):
        return None
    return Reveal(context, ob)


def _detach_faces(me, faces):
    """Give each of these faces corners of its own (every edge of it split), so a bone can take its points without
    taking a neighbour's. The shading stays as it was: the corner normals are written back as custom normals."""
    import bmesh
    normals = np.empty(len(me.loops) * 3, np.float32)
    me.corner_normals.foreach_get("vector", normals)
    bm = bmesh.new()
    bm.from_mesh(me)
    bm.faces.ensure_lookup_table()
    edges = {e for i in faces.tolist() for e in bm.faces[i].edges}
    bmesh.ops.split_edges(bm, edges=list(edges))
    bm.to_mesh(me)          # faces, and the corners of each face, keep their order
    bm.free()
    me.normals_split_custom_set(normals.reshape(-1, 3).tolist())


def _world_rest_mesh(ob, name, with_color=True, merged=None, reveal=None):
    """Copy of the frozen pieces placed where the object stood at bake time, plus per-vertex piece ids, and with
    a Reveal: when each face of the copy is shown (None without one). Faces that are never shown are left out.

    The copy carries a colour attribute "RBD" for game shaders (linear values, not a visible colour):
    R = random per piece, G = when the piece starts to move (0 = first frame, 1 = last or never),
    B = distance of the piece from the impact point (0 = nearest, 1 = farthest), A = 1 on cut faces.
    The caller owns the returned mesh; if anything fails in here the copy is removed again.
    """
    cache, rest = sim.cache_info(ob)[:2]
    me = rest.data.copy()
    opens = None
    try:
        me.name = name
        if reveal is not None:
            me.attributes.new(REVEAL_ATTRIBUTE, "INT", "FACE").data.foreach_set("value", reveal.opens)
        if merged is not None:
            merged.apply(me)
        if reveal is not None:
            _delete_faces(me, _face_ints(me, REVEAL_ATTRIBUTE) >= reveal.frames)
            opens = _face_ints(me, REVEAL_ATTRIBUTE)
            me.attributes.remove(me.attributes[REVEAL_ATTRIBUTE])
        me.transform(cache.matrix_world)
        piece = np.zeros(len(me.vertices), np.int32)
        me.attributes["piece_id"].data.foreach_get("value", piece)
        if with_color:
            pos, quat, pivots = (merged.pos, merged.quat, merged.pivots) if merged is not None else sim.read_cache(ob)[:3]
            impact = cache.get("rbd_impact")
            data = piece_shader_data(pos, quat, pivots, float(cache.get("rbd_fps", 24.0)),
                                     None if impact is None else list(impact))
            loop_vert = np.empty(len(me.loops), np.int32)
            me.loops.foreach_get("vertex_index", loop_vert)
            inside = np.zeros(len(me.polygons), bool)
            if "inside" in me.attributes:
                me.attributes["inside"].data.foreach_get("value", inside)
            totals = np.empty(len(me.polygons), np.int32)
            me.polygons.foreach_get("loop_total", totals)
            rgba = np.ones((len(loop_vert), 4), np.float32)
            rgba[:, :3] = data[piece[loop_vert]]
            rgba[:, 3] = np.repeat(inside, totals).astype(np.float32)
            old = me.color_attributes.get(COLOR_ATTRIBUTE)
            if old is not None:
                me.color_attributes.remove(old)
            col = me.color_attributes.new(COLOR_ATTRIBUTE, "FLOAT_COLOR", "CORNER")
            col.data.foreach_set("color", rgba.reshape(-1))
            me.color_attributes.active_color = col
            me.color_attributes.render_color_index = list(me.color_attributes).index(col)
    except Exception:
        bpy.data.meshes.remove(me)
        raise
    return me, piece, opens


class _Selection:
    """Select exactly the given objects for an exporter, then put the user's selection back."""

    def __init__(self, context, objects):
        self.context, self.objects = context, objects

    def __enter__(self):
        vl = self.context.view_layer
        vl.update()  # objects linked or removed a moment ago are not in the layer until it updates
        self.prev = [o for o in vl.objects if o is not None and o.select_get()]
        self.active = vl.objects.active
        for o in self.prev:
            o.select_set(False)
        for o in self.objects:
            o.select_set(True)
        vl.objects.active = self.objects[0]

    def __exit__(self, *exc):
        vl = self.context.view_layer
        for group, state in ((self.objects, False), (self.prev, True)):
            for o in group:
                try:
                    o.select_set(state)
                except (ReferenceError, RuntimeError):
                    pass
        try:
            vl.objects.active = self.active
        except ReferenceError:
            pass


# ------------------------------------------------------------------ Alembic
def export_alembic(context, ob, filepath):
    """What the viewport shows, frame by frame, with one face set per material.

    Blender writes the face sets (which faces have which material) once, for the faces of the first frame. RBD
    Disconnected Faces in a delete mode changes the faces from frame to frame, and a face that appears later then
    gets a material of the first frame (measured on the glass example: every cut face came back with the outer
    material). So while the file is written, every Disconnected Faces node of the object is set to Constant
    Topology: no face is deleted, a hidden one is shrunk to a point, and the faces of the first frame are the
    faces of every frame. The nodes are put back afterwards."""
    pos, _, _, start = _require_bake(ob)
    switched = [node.inputs["Constant Topology"] for _, node in disconnected_nodes(ob)
                if "Constant Topology" in node.inputs and not node.inputs["Constant Topology"].is_linked
                and not node.inputs["Constant Topology"].default_value]
    try:
        for sock in switched:
            sock.default_value = True
        with _Selection(context, [ob]):
            bpy.ops.wm.alembic_export(filepath=filepath, start=start, end=start + pos.shape[0] - 1,
                                      selected=True, face_sets=True, as_background_job=False)
    finally:
        for sock in switched:
            sock.default_value = False
    return {"file": filepath, "frames": int(pos.shape[0]), "constant_topology_nodes": len(switched)}


# ------------------------------------------------------------------ FBX with one bone per piece
class Rig:
    """Armature (root + one bone per piece) with the baked motion as keyframes, and a skinned copy
    of the pieces. With a Reveal, the cut faces of a piece that are shown from frame k on hang from one more
    bone, a child of the piece's bone, that is scaled to 0 before frame k and to 1 from it: the faces sit
    shrunk to a point until then, in any engine and with any material. `remove()` deletes whatever was
    created, also after a failure half way."""

    def __init__(self, context, ob, collection=None, merged=None, reveal=None):
        self.arm_ob = self.skin = self.action = self.arm = self.mesh = None
        self.reveal_bones = 0
        try:
            self._build(context, ob, collection or context.scene.collection, merged, reveal)
        except Exception:
            self.remove()
            raise

    def _build(self, context, ob, col, merged=None, reveal=None):
        if merged is not None:
            pos, quat, pivots, start = merged.pos, merged.quat, merged.pivots, merged.start
        else:
            pos, quat, pivots, start = _require_bake(ob)
        f, n = pos.shape[:2]
        name = ob.name
        self.arm = arm = bpy.data.armatures.new(name + "_Rig")
        self.arm_ob = arm_ob = bpy.data.objects.new(name + "_Rig", arm)
        col.objects.link(arm_ob)
        self.mesh, piece, opens = _world_rest_mesh(ob, name + "_Skinned", merged=merged, reveal=reveal)
        me = self.mesh
        self.skin = skin = bpy.data.objects.new(name + "_Skinned", me)
        col.objects.link(skin)

        # the faces shown from a later frame: one group, and one bone, per piece and frame
        bone_of = piece.copy()                 # bone number of every vertex; the piece bones are 0..n-1
        groups = []                            # (piece, frame, head) of the bones n, n+1, ...
        if opens is not None and ((opens > 0) & (opens < f)).any():
            late = np.flatnonzero((opens > 0) & (opens < f))
            _detach_faces(me, late)
            piece = np.zeros(len(me.vertices), np.int32)
            me.attributes["piece_id"].data.foreach_get("value", piece)
            bone_of = piece.copy()
            starts = np.empty(len(me.polygons), np.int32)
            totals = np.empty(len(me.polygons), np.int32)
            me.polygons.foreach_get("loop_start", starts)
            me.polygons.foreach_get("loop_total", totals)
            loop_vert = np.empty(len(me.loops), np.int32)
            me.loops.foreach_get("vertex_index", loop_vert)
            co = np.empty(len(me.vertices) * 3, np.float64)
            me.vertices.foreach_get("co", co)
            co = co.reshape(-1, 3)
            face_piece = piece[loop_vert[starts]]
            keys = sorted({(int(face_piece[i]), int(opens[i])) for i in late.tolist()})
            number = {key: n + j for j, key in enumerate(keys)}
            heads = {}
            for i in late.tolist():
                key = (int(face_piece[i]), int(opens[i]))
                verts = loop_vert[starts[i]:starts[i] + totals[i]]
                bone_of[verts] = number[key]
                heads.setdefault(key, []).append(verts)
            for key in keys:
                verts = np.unique(np.concatenate(heads[key]))
                groups.append((key[0], key[1], co[verts].mean(0)))
        self.reveal_bones = len(groups)

        with _Selection(context, [arm_ob]):
            bpy.ops.object.mode_set(mode="EDIT")
            try:
                root = arm.edit_bones.new("root")
                root.head, root.tail = (0.0, 0.0, 0.0), (0.0, 0.1, 0.0)
                pieces = []
                for i in range(n):
                    eb = arm.edit_bones.new(f"piece_{i:04d}")
                    eb.head = Vector(pivots[i])
                    eb.tail = Vector(pivots[i]) + Vector((0.0, 0.1, 0.0))
                    eb.parent = root
                    pieces.append(eb)
                for i, k, head in groups:
                    eb = arm.edit_bones.new(f"piece_{i:04d}_opens_{k:04d}")
                    eb.head = Vector(head)
                    eb.tail = Vector(head) + Vector((0.0, 0.1, 0.0))
                    eb.parent = pieces[i]
            finally:
                bpy.ops.object.mode_set(mode="OBJECT")
        bone_names = [f"piece_{i:04d}" for i in range(n)] + [f"piece_{i:04d}_opens_{k:04d}" for i, k, _ in groups]

        order = np.argsort(bone_of, kind="stable")
        bounds = np.append(0, np.cumsum(np.bincount(bone_of, minlength=len(bone_names))))
        for b, bone in enumerate(bone_names):
            idx = order[bounds[b]:bounds[b + 1]]
            if len(idx):
                skin.vertex_groups.new(name=bone).add(idx.tolist(), 1.0, "REPLACE")
        skin.modifiers.new("Armature", "ARMATURE").object = arm_ob
        skin.parent = arm_ob

        # pose = rest^-1 * (motion of the piece relative to its rest) * rest, expressed per bone
        loc = np.zeros((f, n, 3), np.float32)
        rq = np.zeros((f, n, 4), np.float32)
        for i in range(n):
            rest = arm.bones[f"piece_{i:04d}"].matrix_local
            rest_inv = rest.inverted()
            un_pivot = Matrix.Translation(-Vector(pivots[i]))
            for k in range(f):
                motion = Matrix.Translation(Vector(pos[k, i])) @ Quaternion(quat[k, i]).to_matrix().to_4x4() @ un_pivot
                l, q, _ = (rest_inv @ motion @ rest).decompose()
                loc[k, i], rq[k, i] = l, q
        flip = np.sign(np.sum(rq[1:] * rq[:-1], axis=-1))
        flip[flip == 0] = 1
        rq[1:] *= np.cumprod(flip, axis=0)[..., None]

        self.action = action = bpy.data.actions.new(name + "_RBD")
        slot = action.slots.new(id_type="OBJECT", name=arm_ob.name)
        bag = action.layers.new("Layer").strips.new(type="KEYFRAME").channelbag(slot, ensure=True)
        arm_ob.animation_data_create()
        arm_ob.animation_data.action = action
        arm_ob.animation_data.action_slot = slot
        co = np.empty(f * 2, np.float32)
        co[0::2] = np.arange(start, start + f)
        linear = np.ones(f, np.int32)

        def curves(bone, path, data):
            for c in range(data.shape[1]):
                fc = bag.fcurves.new(f'pose.bones["{bone}"].{path}', index=c, group_name=bone)
                fc.keyframe_points.add(f)
                co[1::2] = data[:, c]
                fc.keyframe_points.foreach_set("co", co)
                fc.keyframe_points.foreach_set("interpolation", linear)
                fc.update()
        for i in range(n):
            curves(bone_names[i], "location", loc[:, i])
            curves(bone_names[i], "rotation_quaternion", rq[:, i])
        for j, (i, k, _) in enumerate(groups):
            # 0 before frame k, 1 from it: an engine that blends keys grows the faces from a point over frame k-1..k
            curves(bone_names[n + j], "scale", np.repeat((np.arange(f) >= k).astype(np.float32)[:, None], 3, axis=1))

    def remove(self):
        for o in (self.skin, self.arm_ob):
            if o is not None:
                bpy.data.objects.remove(o)
        for block, store in ((self.mesh, bpy.data.meshes), (self.arm, bpy.data.armatures),
                             (self.action, bpy.data.actions)):
            if block is not None and block.users == 0:
                store.remove(block)
        self.arm_ob = self.skin = self.action = self.arm = self.mesh = None


def _reveal_info(reveal):
    return reveal.summary() if reveal is not None else {"faces_shown_when_they_open": 0, "faces_never_open": 0}


def export_fbx(context, ob, filepath, keep_rig=False, merge=False, merge_distance=0.01, reveal=None):
    """`merge`: pieces that never come apart share one bone, see Merged. `reveal`: cut faces paired by RBD
    Connected Faces are shown from the frame they come apart on (see Reveal; None = as the viewport does)."""
    cache, _, n, f, start, fps = sim.cache_info(ob) or (None,) * 6
    if cache is None:
        raise RuntimeError("Nothing is baked on this object (or the bake is incomplete). Bake the simulation first.")
    scene = context.scene
    merged = Merged(ob, merge_distance) if merge else None
    shown = _reveal(context, ob, reveal)
    bones = merged.count if merge else n
    rig = Rig(context, ob, merged=merged, reveal=shown)
    prev_range = (scene.frame_start, scene.frame_end)
    prev_fps = (scene.render.fps, scene.render.fps_base)
    ok = False
    try:
        scene.frame_start, scene.frame_end = start, start + f - 1
        # the exporter turns frames into seconds with the scene frame rate: use the one that was baked
        scene.render.fps = max(1, int(round(fps)))
        scene.render.fps_base = scene.render.fps / fps
        with _Selection(context, [rig.arm_ob, rig.skin]):
            bpy.ops.export_scene.fbx(
                filepath=filepath, use_selection=True, object_types={"ARMATURE", "MESH"},
                add_leaf_bones=False, apply_scale_options="FBX_SCALE_UNITS", colors_type="LINEAR",
                prioritize_active_color=True,
                bake_anim=True, bake_anim_use_all_bones=True, bake_anim_use_nla_strips=False,
                bake_anim_use_all_actions=False, bake_anim_force_startend_keying=True,
                bake_anim_simplify_factor=0.0,
            )
        ok = True
    finally:
        scene.frame_start, scene.frame_end = prev_range
        scene.render.fps, scene.render.fps_base = prev_fps
        reveal_bones = rig.reveal_bones
        if not (keep_rig and ok):
            rig.remove()
    return {"file": filepath, "bones": bones + 1 + reveal_bones, "reveal_bones": reveal_bones, "frames": f, "pieces": n,
            "hidden_faces": int(merged.hidden.sum()) if merge else 0, **_reveal_info(shown)}


# ------------------------------------------------------------------ rigid-body VAT
def _pow2(x):
    p = 1
    while p < x:
        p *= 2
    return p


def convert_basis(pos, quat, pivots, basis):
    """Positions and wxyz quaternions expressed in another (possibly mirrored) coordinate basis."""
    c = BASIS[basis]
    det = float(np.linalg.det(c))
    p2 = pos @ c.T
    piv2 = pivots @ c.T
    q2 = quat.copy()
    q2[..., 1:] = det * (quat[..., 1:] @ c.T)  # a rotation axis is a pseudo-vector: it picks up det(C)
    return p2, q2, piv2


def _save_exr(name, pixels, path):
    h, w = pixels.shape[:2]
    img = bpy.data.images.new(name, width=w, height=h, alpha=True, float_buffer=True, is_data=True)
    try:
        img.pixels.foreach_set(np.ascontiguousarray(pixels, np.float32).reshape(-1))
        img.file_format = "OPEN_EXR"
        img.filepath_raw = path
        img.save()
    finally:
        bpy.data.images.remove(img)


def vat_textures(pos, quat, pivots, basis):
    """(position image, rotation image, layout dict). Row k = frame k, one extra row = rest pivots."""
    f, n = pos.shape[:2]
    p2, q2, piv2 = convert_basis(pos, quat, pivots, basis)
    w, h = _pow2(n + 1), _pow2(f + 1)  # one spare column (index n) that never moves, see bounds below
    tex_pos = np.zeros((h, w, 4), np.float32)
    tex_rot = np.zeros((h, w, 4), np.float32)
    tex_rot[..., 3] = 1.0
    tex_pos[:f, :n, :3] = p2
    tex_pos[:f, :n, 3] = 1.0
    tex_pos[f, :n, :3] = piv2
    tex_pos[f, :n, 3] = 1.0
    tex_rot[:f, :n, :3] = q2[..., 1:]
    tex_rot[:f, :n, 3] = q2[..., 0]
    lo = np.minimum(p2.reshape(-1, 3).min(0), piv2.min(0))
    hi = np.maximum(p2.reshape(-1, 3).max(0), piv2.max(0))
    layout = {"width": w, "height": h, "piece_count": n, "frame_count": f, "pivot_row": f, "static_column": n,
              "pivot_bounds_min": lo.tolist(), "pivot_bounds_max": hi.tolist()}
    return tex_pos, tex_rot, layout


def _add_bounds_triangles(me, lo, hi, static_piece, size=1e-3):
    """Append one millimetre-sized triangle at each of two opposite corners; returns the new piece ids."""
    import bmesh
    bm = bmesh.new()
    bm.from_mesh(me)
    layer = bm.verts.layers.int["piece_id"]
    for corner, sign in ((lo, 1.0), (hi, -1.0)):
        c = np.asarray(corner, np.float64)
        vs = [bm.verts.new(tuple(c + sign * size * np.array(d))) for d in ((0, 0, 0), (1, 0, 0), (0, 1, 1))]
        for v in vs:
            v[layer] = static_piece
        bm.faces.new(vs)
    bm.to_mesh(me)
    bm.free()
    piece = np.zeros(len(me.vertices), np.int32)
    me.attributes["piece_id"].data.foreach_get("value", piece)
    return piece


def _lookup_as_second_uv(me, lookup):
    """Store the lookup UVs as the SECOND UV layer (TEXCOORD1 in an engine), whatever the mesh had:
    layers after the first are taken off, "VAT" is added, and they are put back behind it."""
    if len(me.uv_layers) >= 8:
        raise RuntimeError("The mesh has 8 UV maps, the most Blender allows, so there is no room for the VAT "
                           "lookup map. Remove one UV map to export VAT.")
    taken = {layer.name for layer in me.uv_layers}
    vat_name = "VAT"                            # unless the mesh has a map of that name already
    while vat_name in taken:
        vat_name += "_lookup"
    active = me.uv_layers.active.name if me.uv_layers.active is not None else None
    render = next((layer.name for layer in me.uv_layers if layer.active_render), None)
    later = []
    for layer in list(me.uv_layers)[1:]:
        data = np.empty(len(me.loops) * 2, np.float32)
        layer.uv.foreach_get("vector", data)
        later.append((layer.name, data))
    for layer_name, _ in later:
        me.uv_layers.remove(me.uv_layers[layer_name])
    if len(me.uv_layers) == 0:
        me.uv_layers.new(name="UVMap")          # channel 0 has to exist for the lookup map to be channel 1
    me.uv_layers.new(name=vat_name, do_init=False).uv.foreach_set("vector", lookup.reshape(-1))
    for layer_name, data in later:
        me.uv_layers.new(name=layer_name, do_init=False).uv.foreach_set("vector", data)
    names = [layer.name for layer in me.uv_layers]
    if active in names:
        me.uv_layers.active = me.uv_layers[active]
    if render in names:
        me.uv_layers[render].active_render = True
    return names.index(vat_name)


def _dump_json(meta):
    """Indented like json.dumps(indent=1), except that long lists of numbers stay on one line."""
    lines = []
    for key, value in meta.items():
        if isinstance(value, list) and len(value) > 16:
            text = json.dumps(value, separators=(",", ":"))
        else:
            text = json.dumps(value, indent=1).replace("\n", "\n ")
        lines.append(f" {json.dumps(key)}: {text}")
    return "{\n" + ",\n".join(lines) + "\n}\n"


def export_vat(context, ob, directory, name=None, basis="UNITY", merge=False, merge_distance=0.01, reveal=None):
    """`merge`: pieces that never come apart share one texture column, see Merged. `reveal`: cut faces paired by
    RBD Connected Faces are shown from the frame they come apart on (see Reveal; None = as the viewport does).
    The frame is in the lookup UV (v = -frame), and the shader hides the face before it."""
    pos, quat, pivots, start = _require_bake(ob)
    source_count = len(pivots)
    merged = Merged(ob, merge_distance) if merge else None
    shown = _reveal(context, ob, reveal)
    if merge:
        pos, quat, pivots = merged.pos, merged.quat, merged.pivots
    fps = sim.cache_info(ob)[5]
    scene = context.scene
    name = name or bpy.path.clean_name(ob.name)
    os.makedirs(directory, exist_ok=True)
    tex_pos, tex_rot, layout = vat_textures(pos, quat, pivots, basis)
    paths = {k: os.path.join(directory, name + suffix) for k, suffix in
             (("pos.exr", "_pos.exr"), ("rot.exr", "_rot.exr"), ("mesh.fbx", "_mesh.fbx"), ("vat.json", ".json"))}
    _save_exr(name + "_pos", tex_pos, paths["pos.exr"])
    _save_exr(name + "_rot", tex_rot, paths["rot.exr"])

    me = mesh_ob = None
    try:
        me, piece, opens = _world_rest_mesh(ob, name + "_VAT", merged=merged, reveal=shown)
        co = np.empty(len(me.vertices) * 3, np.float32)
        me.vertices.foreach_get("co", co)
        reach = float(np.linalg.norm(co.reshape(-1, 3) - pivots[piece], axis=1).max())
        # Game engines cull by the bounds of the rest mesh, and a prefab cannot store wider ones.
        # Two tiny triangles at the corners of the whole animation's bounding box make the mesh
        # itself carry those bounds. They look up the static texel column, so they never move.
        lo = pos.reshape(-1, 3).min(0) - reach
        hi = pos.reshape(-1, 3).max(0) + reach
        piece = _add_bounds_triangles(me, lo, hi, static_piece=layout["static_column"])
        loop_vert = np.empty(len(me.loops), np.int32)
        me.loops.foreach_get("vertex_index", loop_vert)
        lookup = np.zeros((len(loop_vert), 2), np.float32)
        lookup[:, 0] = (piece[loop_vert] + 0.5) / layout["width"]
        lookup[:, 1] = 0.5
        if opens is not None:
            # v = -k on the corners of a face shown from frame k on (k >= 1). Every other face keeps 0.5, the value
            # of exports that had no such faces, so a shader that ignores v shows all faces, as it always did.
            totals = np.empty(len(me.polygons), np.int32)
            me.polygons.foreach_get("loop_total", totals)
            later = np.zeros(len(me.polygons), np.float32)       # the two bounds triangles are the last faces
            later[:len(opens)] = np.where((opens > 0) & (opens < layout["frame_count"]), opens, 0)
            corner = np.repeat(later, totals)
            lookup[:, 1] = np.where(corner > 0, -corner, 0.5)
        lookup_uv_index = _lookup_as_second_uv(me, lookup)
        mesh_ob = bpy.data.objects.new(name + "_VAT", me)
        scene.collection.objects.link(mesh_ob)
        with _Selection(context, [mesh_ob]):
            bpy.ops.export_scene.fbx(
                filepath=paths["mesh.fbx"], use_selection=True, object_types={"MESH"},
                apply_scale_options="FBX_SCALE_UNITS", bake_space_transform=(basis == "UNITY"), colors_type="LINEAR",
                prioritize_active_color=True,
                bake_anim=False, mesh_smooth_type="FACE",
            )
    finally:
        if mesh_ob is not None:
            bpy.data.objects.remove(mesh_ob)
        if me is not None and me.users == 0:
            bpy.data.meshes.remove(me)

    meta = {
        "schema": VAT_SCHEMA,
        "basis": basis,
        "basis_matrix_from_blender": BASIS[basis].tolist(),
        "fps": fps,
        "start_frame": start,
        "lookup_uv_layer": "VAT, the second UV channel of the mesh (TEXCOORD1): u = (piece + 0.5) / width; "
                           "v = 0.5, or -k on a cut face that is hidden before frame k (it opens on frame k)",
        "lookup_uv_index": lookup_uv_index,
        "position_file": os.path.basename(paths["pos.exr"]),
        "rotation_file": os.path.basename(paths["rot.exr"]),
        "mesh_file": os.path.basename(paths["mesh.fbx"]),
        "unity_files": "shader, set-up menu and player component for Unity: " + UNITY_FILES_URL,
        "merged": "pieces that never come apart share one column" if merge else "one column per piece",
        "source_piece_count": source_count,
        "position_texture": {"file": os.path.basename(paths["pos.exr"]),
                             "rgb": "piece pivot position per frame, object space, Blender units (metres)", "a": "1"},
        "rotation_texture": {"file": os.path.basename(paths["rot.exr"]),
                             "rgba": "quaternion xyzw, rotation of the piece relative to its rest pose"},
        "rows": "row k (v = (k + 0.5) / height) is frame k; row 'pivot_row' holds the rest pivots",
        "decode": "p = pivot_f + rotate(q_f, vertex - pivot_rest); n = rotate(q_f, normal); t.xyz = rotate(q_f, t.xyz)",
        # extents of the whole animation, for the renderer bounds (a rest-pose bound would get culled)
        "animation_bounds_min": (np.array(layout["pivot_bounds_min"]) - reach).tolist(),
        "animation_bounds_max": (np.array(layout["pivot_bounds_max"]) + reach).tolist(),
        "bounds_note": "the mesh carries these bounds itself (two 1 mm triangles at opposite corners)",
        "vertex_color": "linear RGBA: R random per piece, G start of motion 0..1 of the clip, "
                        "B distance from the impact point 0..1, A 1 on cut faces",
        "import_notes": "textures: no sRGB, no mipmaps, no compression, point filter, clamp, RGBAHalf or RGBAFloat",
        "cut_faces": "cut faces paired by RBD Connected Faces: hidden by the shader (moved out of view) before the "
                     "frame they come apart on, shown from then on; faces that never come apart are not in the mesh"
                     if shown is not None else "every face is shown on every frame",
        "cut_faces_shown_when_they_open": _reveal_info(shown)["faces_shown_when_they_open"],
        "cut_faces_left_out": _reveal_info(shown)["faces_never_open"],
        **layout,
    }
    events = sim.read_events(ob)
    meta.update({
        "events": "cracks opening between neighbouring pieces, sorted by time. event_times: seconds from the "
                  "start of the clip; event_positions: xyz in the object space of the mesh; event_sizes: metres "
                  "(square root of the area that came apart); event_speeds: how fast the gap opens, m/s",
        "event_count": int(len(events)),
        "event_times": [round(float(x), 4) for x in events[:, 0] / fps],
        "event_positions": [round(float(x), 4) for x in (events[:, 1:4] @ BASIS[basis].T).reshape(-1)],
        "event_sizes": [round(float(x), 4) for x in events[:, 4]],
        "event_speeds": [round(float(x), 3) for x in events[:, 5]],
    })
    with open(paths["vat.json"], "w", encoding="utf-8") as fh:
        fh.write(_dump_json(meta))
    return {"files": list(paths.values()), "json": paths["vat.json"], "events": int(len(events)), "pieces": source_count,
            "hidden_faces": int(merged.hidden.sum()) if merge else 0, **_reveal_info(shown), **layout}
