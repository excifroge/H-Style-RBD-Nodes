"""Headless checks of the RBD nodes (the H-Style node groups).
Run: blender --background --factory-startup --python-exit-code 1 --python Tests/test_nodes.py -- <out_dir> [case ...]
"""
import json
import os
import sys

import bpy
import numpy as np

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import common as T  # noqa: E402
from Extension import core, graph, nodes_rbd, sim  # noqa: E402

args = sys.argv[sys.argv.index("--") + 1:]
OUT = args[0]
ONLY = set(args[1:])
REP = T.Report("test_nodes", OUT, "NODES")


def wanted(name):
    return not ONLY or name in ONLY


def network(ob, node_tree, inputs=None, output="Geometry"):
    """A modifier whose tree is: Group Input -> <node_tree as ONE node> -> Group Output (the chosen output)."""
    tree = bpy.data.node_groups.new("Test Network", "GeometryNodeTree")
    tree.interface.new_socket("Geometry", in_out="INPUT", socket_type="NodeSocketGeometry")
    tree.interface.new_socket("Geometry", in_out="OUTPUT", socket_type="NodeSocketGeometry")
    gin, gout = tree.nodes.new("NodeGroupInput"), tree.nodes.new("NodeGroupOutput")
    node = tree.nodes.new("GeometryNodeGroup")
    node.node_tree = node_tree
    tree.links.new(gin.outputs[0], node.inputs["Geometry"])
    tree.links.new(node.outputs[output], gout.inputs[0])
    for name, value in (inputs or {}).items():
        node.inputs[name].default_value = value
    mod = ob.modifiers.new("RBD", "NODES")
    mod.node_group = tree
    return mod, tree, node


def show(tree, node, output):
    gout = next(n for n in tree.nodes if n.bl_idname == "NodeGroupOutput")
    tree.links.new(node.outputs[output], gout.inputs[0])
    bpy.context.view_layer.update()


def edges_of(ob):
    """Constraint geometry as numpy: piece at both ends, strength, area, anchor, end positions, face count."""
    dg = bpy.context.evaluated_depsgraph_get()
    me = ob.evaluated_get(dg).to_mesh()
    n_e = len(me.edges)
    ev = np.empty(n_e * 2, np.int32)
    me.edges.foreach_get("vertices", ev)
    piece = np.zeros(len(me.vertices), np.int32)
    me.attributes["piece_id"].data.foreach_get("value", piece)
    out = {}
    for name, width in (("strength", 1), ("area", 1), ("anchor", 3)):
        a = np.empty(n_e * width, np.float32)
        me.attributes[name].data.foreach_get("value" if width == 1 else "vector", a)
        out[name] = a.reshape(n_e, width) if width > 1 else a
    co = np.empty(len(me.vertices) * 3, np.float32)
    me.vertices.foreach_get("co", co)
    faces = len(me.polygons)
    ob.evaluated_get(dg).to_mesh_clear()
    ev = ev.reshape(-1, 2)
    return piece[ev], out["strength"], out["area"], out["anchor"], co.reshape(-1, 3)[ev], faces


def piece_sizes(em):
    size = np.zeros((em.n_pieces, 3))
    for k in range(3):
        lo, hi = np.full(em.n_pieces, np.inf), np.full(em.n_pieces, -np.inf)
        np.minimum.at(lo, em.piece, em.co[:, k])
        np.maximum.at(hi, em.piece, em.co[:, k])
        size[:, k] = hi - lo
    return size


# ---------------------------------------------------------------- RBD Material Fracture
if wanted("material_fracture"):
    c = REP.case("material_fracture")
    try:
        bpy.ops.wm.read_factory_settings(use_empty=True)
        group = nodes_rbd.material_fracture()
        iface = [(it.name, it.item_type, it.in_out if it.item_type == "SOCKET" else "") for it in group.interface.items_tree]
        c.set(inputs=len([i for i in iface if i[2] == "INPUT"]), panels=[i[0] for i in iface if i[1] == "PANEL"],
              outputs=[i[0] for i in iface if i[2] == "OUTPUT"], nodes_inside=len(group.nodes))
        c.check("three_streams_out", [i[0] for i in iface if i[2] == "OUTPUT"] == ["Geometry", "Constraint Geometry", "Proxy Geometry"])
        c.check("four_inputs_h_style", [i[0] for i in iface if i[2] == "INPUT"][:4]
                == ["Geometry", "Constraint Geometry", "Proxy Geometry", "Extra Points"])

        wall = T.add_object("Wall", T.box("Wall", (4.0, 0.4, 2.0), (0.0, 0.0, 1.0)))
        mod, tree, node = network(wall, group, {"Scatter Points": 60, "Random Seed": 3, "Primary Strength": 4.0})
        c.set(node_inputs=[s.name for s in node.inputs])
        bpy.context.view_layer.update()
        em = core.EvalMesh(wall)
        c.check("no_node_warnings", len(mod.node_warnings) == 0, [w.message for w in mod.node_warnings][:3])
        c.check("concrete_pieces", 55 <= em.n_pieces <= 60 and em.has_pieces and bool(em.inside.any()) and em.open_edges() == 0, em.n_pieces)
        vol = em.piece_volumes()
        c.check("volume_conserved", abs(float(vol.sum()) / (4.0 * 0.4 * 2.0) - 1.0) < 1e-3, round(float(vol.sum()), 5))

        # the constraint geometry, against the reference in the solver code (hashing of shared corners)
        ref = {(a, b): (point, area) for a, b, point, area in sim.adjacency(em, em.n_pieces)}
        show(tree, node, "Constraint Geometry")
        ends, strength, area, anchor, ends_co, faces = edges_of(wall)
        got = {(int(min(e)), int(max(e))): k for k, e in enumerate(ends)}
        mean_pivot = em.vertex_means()
        c.set(bonds=len(got), reference_bonds=len(ref),
              strength_range=[round(float(strength.min()), 2), round(float(strength.max()), 2)] if len(strength) else None)
        c.check("constraints_are_edges_only", faces == 0 and len(ends) > 100, [faces, len(ends)])
        c.check("one_edge_per_pair", len(got) == len(ends))
        c.check("same_pairs_as_reference", set(got) == set(ref), [len(set(got) - set(ref)), len(set(ref) - set(got))])
        if set(got) == set(ref):
            rel = max(abs(float(area[k]) / ref[p][1] - 1.0) for p, k in got.items())
            off = max(float(np.linalg.norm(anchor[k] - ref[p][0])) for p, k in got.items())
            c.set(worst_area_error=round(rel, 4), worst_anchor_error_m=round(off, 4))
            c.check("same_contact_areas", rel < 0.01, round(rel, 4))
            c.check("anchors_on_the_shared_faces", off < 0.05, round(off, 4))
        c.check("edges_run_from_pivot_to_pivot", float(np.abs(ends_co - mean_pivot[ends]).max()) < 1e-3,
                round(float(np.abs(ends_co - mean_pivot[ends]).max()), 5))
        expect = 4.0 * np.clip(np.sqrt(area / float(np.median(area))), 0.35, 2.5)
        c.check("strength_follows_area", float(np.abs(strength - expect).max()) < 1e-3, round(float(np.abs(strength - expect).max()), 5))
        node.inputs["Strength Variance"].default_value = 0.5
        node.inputs["Scale by Contact Area"].default_value = False
        bpy.context.view_layer.update()
        strength2 = edges_of(wall)[1]
        c.check("variance_spreads_strength", float(strength2.min()) >= 2.0 - 1e-4 and float(strength2.max()) <= 6.0 + 1e-4
                and float(np.std(strength2)) > 0.5, [round(float(strength2.min()), 2), round(float(strength2.max()), 2)])
        node.inputs["Constraints"].default_value = False
        bpy.context.view_layer.update()
        dg = bpy.context.evaluated_depsgraph_get()
        c.check("constraints_can_be_switched_off", len(wall.evaluated_get(dg).data.vertices) == 0)
        node.inputs["Constraints"].default_value = True

        # proxy geometry: the same pieces without interior detail
        node.inputs["Detail"].default_value = True
        node.inputs["Noise Amplitude"].default_value = 0.05
        show(tree, node, "Proxy Geometry")
        proxy = core.EvalMesh(wall)
        show(tree, node, "Geometry")
        rough = core.EvalMesh(wall)
        c.check("proxy_is_the_flat_shape", proxy.n_pieces == rough.n_pieces and len(proxy.co) == len(rough.co)
                and float(np.abs(proxy.co - rough.proxy_co).max()) < 1e-6 and float(np.abs(rough.co - rough.proxy_co).max()) > 0.01)
        node.inputs["Detail"].default_value = False

        # ---- Material Type: Glass (a pane), Wood (splinters)
        node.inputs["Material Type"].default_value = "Glass"
        node.inputs["Impact Point"].default_value = (0.5, 0.0, 1.2)
        node.inputs["Radial Crack Number"].default_value = 12
        node.inputs["Concentric Crack Number"].default_value = 5
        node.inputs["Impact Spread"].default_value = 3.0
        bpy.context.view_layer.update()
        glass = core.EvalMesh(wall)
        c.set(glass_pieces=glass.n_pieces)
        # a pane is cut straight through: every piece reaches both faces of the wall (y = -0.2 and y = +0.2)
        lo, hi = np.full(glass.n_pieces, np.inf), np.full(glass.n_pieces, -np.inf)
        np.minimum.at(lo, glass.piece, glass.co[:, 1])
        np.maximum.at(hi, glass.piece, glass.co[:, 1])
        c.check("glass_is_cut_through", 30 <= glass.n_pieces <= 60 and float(lo.max()) < -0.199 and float(hi.min()) > 0.199,
                [glass.n_pieces, round(float(lo.max()), 3), round(float(hi.min()), 3)])
        node.inputs["Material Type"].default_value = "Wood"
        node.inputs["Scatter Points"].default_value = 30
        bpy.context.view_layer.update()
        size = piece_sizes(core.EvalMesh(wall))
        c.set(wood_pieces=len(size), wood_median_size=[round(float(x), 2) for x in np.median(size, axis=0)])
        c.check("wood_splinters_along_the_longest_side", float(np.median(size[:, 0])) > 3.0 * float(np.median(size[:, 2])),
                [round(float(x), 2) for x in np.median(size, axis=0)])
        node.inputs["Fracture Direction"].default_value = "Z"
        bpy.context.view_layer.update()
        size = piece_sizes(core.EvalMesh(wall))
        c.check("grain_direction_can_be_chosen", float(np.median(size[:, 2])) > 1.5 * float(np.median(size[:, 0])),
                [round(float(x), 2) for x in np.median(size, axis=0)])

        # ---- Extra Points: the cell points come from upstream
        node.inputs["Material Type"].default_value = "Concrete"
        pts = bpy.data.meshes.new("Seeds")
        seeds = [(-1.5 + 0.6 * i, 0.0, 0.5 + 1.0 * (i % 2)) for i in range(6)]
        pts.from_pydata(seeds, [], [])
        seed_ob = bpy.data.objects.new("Seeds", pts)
        bpy.context.scene.collection.objects.link(seed_ob)
        info = tree.nodes.new("GeometryNodeObjectInfo")
        info.inputs["Object"].default_value = seed_ob
        tree.links.new(info.outputs["Geometry"], node.inputs["Extra Points"])
        bpy.context.view_layer.update()
        mine = core.EvalMesh(wall)
        centres = mine.piece_centroids()
        nearest = [int(np.argmin(np.linalg.norm(centres - np.array(s), axis=1))) for s in seeds]
        c.set(pieces_from_extra_points=mine.n_pieces)
        c.check("extra_points_are_the_cells", mine.n_pieces == 6 and len(set(nearest)) == 6
                and all(np.linalg.norm(centres[n] - np.array(s)) < 0.6 for n, s in zip(nearest, seeds)), mine.n_pieces)
    except Exception:
        c.error()
    c.done()


# ---------------------------------------------------------------- the chain of nodes, baked
def chain(ob, *kinds):
    """A modifier whose tree is Group Input -> one node per kind -> Group Output, the three streams wired through."""
    tree = bpy.data.node_groups.new("RBD " + ob.name, "GeometryNodeTree")
    tree.interface.new_socket("Geometry", in_out="INPUT", socket_type="NodeSocketGeometry")
    tree.interface.new_socket("Geometry", in_out="OUTPUT", socket_type="NodeSocketGeometry")
    gin, gout = tree.nodes.new("NodeGroupInput"), tree.nodes.new("NodeGroupOutput")
    nodes, last = {}, None
    for kind in kinds:
        node = tree.nodes.new("GeometryNodeGroup")
        node.node_tree = nodes_rbd.NODES[kind][1]()
        if last is None:
            tree.links.new(gin.outputs[0], node.inputs["Geometry"])
        else:
            for name in ("Geometry", "Constraint Geometry", "Proxy Geometry"):
                if name in last.outputs and name in node.inputs:
                    tree.links.new(last.outputs[name], node.inputs[name])
        nodes[kind], last = node, node
    tree.links.new(last.outputs["Geometry"], gout.inputs[0])
    mod = ob.modifiers.new("RBD", "NODES")
    mod.node_group = tree
    return mod, tree, nodes


def fresh(frame_end=60):
    bpy.ops.wm.read_factory_settings(use_empty=True)
    bpy.context.scene.frame_start, bpy.context.scene.frame_end = 1, frame_end


def played(ob, k):
    """The evaluated object at cache frame k against the cache itself: largest difference in metres."""
    pos, quat, piv, start = sim.read_cache(ob)
    rest = sim.rest_pieces(ob)[0]
    bpy.context.scene.frame_set(start + k)
    want = pos[k][rest.piece] + T.qrot(quat[k][rest.piece], rest.co - piv[rest.piece])
    return float(np.abs(core.EvalMesh(ob).co - want).max())


F, S, CFG, CON, CLU = (nodes_rbd.KIND_MATERIAL_FRACTURE, nodes_rbd.KIND_BULLET_SOLVER, nodes_rbd.KIND_CONFIGURE,
                       nodes_rbd.KIND_CONSTRAINT_PROPERTIES, nodes_rbd.KIND_CLUSTER)

if wanted("solver"):
    c = REP.case("solver")
    try:
        import time
        fresh(40)
        wall = T.add_object("Wall", T.box("Wall", (4.0, 0.4, 2.0), (0.0, 0.0, 1.0)))
        mod, tree, n = chain(wall, F, S)
        n[F].inputs["Scatter Points"].default_value = 60
        n[S].inputs["End Frame"].default_value = 40
        bpy.context.view_layer.update()
        c.check("no_node_warnings", len(mod.node_warnings) == 0, [w.message for w in mod.node_warnings][:3])
        visible = [s.name for s in n[S].inputs if s.enabled and not s.hide]
        c.check("solver_settings_stay_visible", all(name in visible for name in ("Bullet Substeps", "Density", "Ground Plane",
                                                                              "Collision Objects", "Gravity", "Start Frame")), visible)
        before = core.EvalMesh(wall)
        counts = T.datablock_counts()
        res = sim.bake_many(bpy.context, [wall])[0]
        pos, quat, piv, start = sim.read_cache(wall)
        added = {k: T.datablock_counts()[k] - counts[k] for k in counts if T.datablock_counts()[k] != counts[k]}
        c.set(pieces=res.pieces, frames=res.frames, glue=res.glue, moved=res.moved, bake_s=round(res.seconds, 2), added=added)
        c.check("baked_onto_the_node", bool(n[S].inputs["Baked"].default_value) and sim.is_baked(wall)
                and res.pieces == before.n_pieces and res.frames == 40 and added == {"objects": 2, "meshes": 2}, added)
        # the glue is the constraint geometry that arrives at the solver
        # (the reference in the solver code may miss a bond or two over a small shared face that the node finds)
        reference = {p[:2] for p in sim.adjacency(before, before.n_pieces)}
        wired = {p[:2] for p in sim.read_contacts(wall)}
        c.check("glue_from_the_constraint_geometry", res.glue == len(wired) > 100 and reference <= wired
                and len(wired - reference) <= 0.02 * len(reference), [res.glue, len(reference), len(wired - reference)])
        c.check("a_glued_wall_on_the_ground_stands", res.moved == 0 and res.events == 0, [res.moved, res.events])
        c.check("first_frame_is_rest", float(np.abs(pos[0] - piv).max()) < 1e-4)
        c.check("playback_matches_cache", max(played(wall, k) for k in (0, 10, 39)) < 1e-4)
        ts = []
        for k in range(1, 31):
            t = time.perf_counter()
            bpy.context.scene.frame_set(k)
            bpy.context.evaluated_depsgraph_get()
            ts.append(time.perf_counter() - t)
        ms = 1000 * sum(ts[1:]) / (len(ts) - 1)
        c.set(scrub_ms_per_frame=round(ms, 2))
        # the fracture upstream is not evaluated again while a bake is shown
        c.check("scrub_is_cheap", ms < 5.0, round(ms, 2))

        # ---- RBD Configure: velocity, activity, activation
        fresh(40)
        wall = T.add_object("Wall", T.box("Wall", (4.0, 0.4, 2.0), (0.0, 0.0, 3.0)))
        mod, tree, n = chain(wall, F, CFG, S)
        n[F].inputs["Scatter Points"].default_value = 40
        n[F].inputs["Constraints"].default_value = False
        n[S].inputs["End Frame"].default_value = 40
        n[S].inputs["Ground Plane"].default_value = False
        cfg = n[CFG]
        cfg.inputs["Set Initial Velocity"].default_value = True
        cfg.inputs["Velocity Type"].default_value = "Constant"
        cfg.inputs["Velocity"].default_value = (0.0, 0.0, 6.0)
        res = sim.bake_many(bpy.context, [wall])[0]
        pos, quat, piv, start = sim.read_cache(wall)
        step = pos[1] - pos[0]
        c.set(first_step_m=[round(float(step[:, 2].min()), 4), round(float(step[:, 2].max()), 4)], expected=round(6.0 / 24, 4))
        c.check("velocity_attribute_is_the_launch_speed", res.glue == 0 and float(np.abs(step - np.array([0.0, 0.0, 6.0 / 24])).max()) < 1e-4,
                round(float(np.abs(step - np.array([0.0, 0.0, 6.0 / 24])).max()), 6))
        apex = float((pos[..., 2].max(0) - piv[:, 2]).mean()) - 6.0 / 24
        c.check("flies_as_high_as_it_should", abs(apex / (36.0 / (2 * 9.81)) - 1.0) < 0.08, round(apex, 3))
        # the object turned: the velocity is given in the space of the object
        sim.free_cache(wall)
        c.check("free_clears_the_node", not n[S].inputs["Baked"].default_value and n[S].inputs["Cache"].default_value is None
                and not sim.is_baked(wall) and not [o for o in bpy.data.objects if o.name.startswith("RBD ")])
        wall.rotation_euler = (0.0, 1.5707963, 0.0)       # local +Z now points along world +X
        bpy.context.view_layer.update()
        sim.bake_many(bpy.context, [wall])
        pos, quat, piv, start = sim.read_cache(wall)
        step = pos[1] - pos[0]
        c.check("velocity_follows_the_object", float(np.abs(step - np.array([6.0 / 24, 0.0, 0.0])).max()) < 1e-4,
                [round(float(x), 4) for x in step.mean(0)])
        sim.free_cache(wall)
        wall.rotation_euler = (0.0, 0.0, 0.0)

        # inactive where the pivot is on the left: Selection is a field
        cfg.inputs["Set Initial Velocity"].default_value = False
        cfg.inputs["Set Active"].default_value = True
        cfg.inputs["Active"].default_value = False
        pivot = tree.nodes.new("GeometryNodeInputNamedAttribute")
        pivot.data_type = "FLOAT_VECTOR"
        pivot.inputs["Name"].default_value = "rbd_pivot"
        split = tree.nodes.new("ShaderNodeSeparateXYZ")
        less = tree.nodes.new("FunctionNodeCompare")
        less.operation = "LESS_THAN"
        tree.links.new(pivot.outputs["Attribute"], split.inputs[0])
        tree.links.new(split.outputs["X"], less.inputs[0])
        tree.links.new(less.outputs["Result"], cfg.inputs["Selection"])
        bpy.context.view_layer.update()
        res = sim.bake_many(bpy.context, [wall])[0]
        pos, quat, piv, start = sim.read_cache(wall)
        travel = np.linalg.norm(pos - piv[None], axis=-1).max(0)
        left = piv[:, 0] < 0.0
        c.set(inactive=int(left.sum()), anchored=res.anchored, moved=res.moved)
        c.check("inactive_pieces_stay", res.anchored == int(left.sum()) > 5 and float(travel[left].max()) == 0.0
                and float(travel[~left].min()) > 0.5, [res.anchored, int(left.sum())])
        sim.free_cache(wall)

        # activation as a wave from the left end: pieces are let go one after the other
        cfg.inputs["Set Active"].default_value = False
        for link in list(cfg.inputs["Selection"].links):
            tree.links.remove(link)
        cfg.inputs["Set Activation"].default_value = True
        cfg.inputs["Activation Type"].default_value = "Radial Wave"
        cfg.inputs["Wave Origin"].default_value = (-2.0, 0.0, 0.0)
        cfg.inputs["Wave Speed"].default_value = 4.0
        res = sim.bake_many(bpy.context, [wall])[0]
        pos, quat, piv, start = sim.read_cache(wall)
        moving = np.linalg.norm(pos - piv[None], axis=-1) > 1e-4
        first = np.where(moving.any(0), moving.argmax(0), 999)
        dist = np.linalg.norm(piv - np.array(wall.matrix_world.translation) - np.array([-2.0, 0.0, 0.0]), axis=1)
        expect = np.ceil(dist / 4.0 * 24 - 1e-6)              # the frame the wave arrives on
        c.set(first_moving_frame=[int(first.min()), int(first.max())])
        # (a piece cannot fall before it is let go; one resting on pieces that are still held starts a little later)
        # (the wave is timed from the pivot written by the fracture, the solver uses the centre of mass: a frame
        # of difference at most; a piece resting on pieces that are still held starts a little later)
        c.check("wave_releases_in_order", float(np.abs(first - expect).max()) <= 2.0 and float(np.corrcoef(first, dist)[0, 1]) > 0.97,
                [int((first - expect).min()), int((first - expect).max()), round(float(np.corrcoef(first, dist)[0, 1]), 3)])
        sim.free_cache(wall)

        # ---- constraints: properties, clusters
        fresh(40)
        wall = T.add_object("Wall", T.box("Wall", (4.0, 0.4, 2.0), (0.0, 0.0, 1.0)))
        mod, tree, n = chain(wall, F, CLU, CON, CFG, S)
        n[F].inputs["Scatter Points"].default_value = 60
        n[F].inputs["Primary Strength"].default_value = 2.0
        n[F].inputs["Scale by Contact Area"].default_value = False
        n[CLU].inputs["Size"].default_value = 0.8
        n[CLU].inputs["Strength Scale"].default_value = 10.0
        n[CON].inputs["Operation"].default_value = "Multiply By"
        n[CON].inputs["Strength"].default_value = 1.5
        n[S].inputs["End Frame"].default_value = 40
        bpy.context.view_layer.update()
        pairs, strength = graph.constraints(wall, mod, n[S])
        levels = sorted({round(float(x), 3) for x in strength})
        c.set(bonds=len(pairs), strength_levels=levels)
        c.check("cluster_and_properties_shape_the_strength", levels == [3.0, 30.0] and 0.1 < float((strength > 10).mean()) < 0.9,
                [levels, round(float((strength > 10).mean()), 2)])
        em = core.EvalMesh(wall)
        c.check("every_bond_arrives_at_the_solver", {p[:2] for p in sim.adjacency(em, em.n_pieces)} <= {p[:2] for p in pairs})
        # a blast from the middle: with the wall glued, fewer pieces come off than without
        n[CFG].inputs["Set Initial Velocity"].default_value = True
        n[CFG].inputs["Origin"].default_value = (0.0, -0.4, 1.0)
        n[CFG].inputs["Speed"].default_value = 6.0
        n[CFG].inputs["Falloff Radius"].default_value = 1.6
        glued = sim.bake_many(bpy.context, [wall])[0]
        c.check("glue_breaks_where_the_blast_is", glued.glue == len(pairs) and 0 < glued.events < glued.glue, [glued.events, glued.glue])
        sim.free_cache(wall)
        n[CON].inputs["Operation"].default_value = "Set To"
        n[CON].inputs["Strength"].default_value = 0.0
        loose = sim.bake_many(bpy.context, [wall])[0]
        c.set(cracks_glued=glued.events, cracks_without_strength=loose.events)
        c.check("constraint_strength_matters", loose.events > glued.events, [loose.events, glued.events])

        # ---- exports read the bake from the node
        from Extension import export
        info = export.export_fbx(bpy.context, wall, os.path.join(OUT, "nodes_wall.fbx"), merge=True)
        vat = export.export_vat(bpy.context, wall, OUT, "nodes_wall", "UNITY")
        c.check("exports_work", os.path.getsize(os.path.join(OUT, "nodes_wall.fbx")) > 10000 and info["pieces"] == loose.pieces
                and vat["piece_count"] == loose.pieces and vat["events"] == loose.events, [info["bones"], vat["piece_count"]])

        # ---- two objects with their own networks, one simulation; a failure while writing the second undoes the first
        fresh(40)
        a = T.add_object("A", T.box("A", (0.6, 0.6, 0.6), (-2.0, 0.0, 0.5)))
        b_ = T.add_object("B", T.box("B", (0.4, 2.0, 1.6), (0.0, 0.0, 0.8)))
        ma, ta, na = chain(a, F, CFG, S)
        mb, tb, nb = chain(b_, F, S)
        na[F].inputs["Scatter Points"].default_value = 14
        na[F].inputs["Constraints"].default_value = False
        na[CFG].inputs["Set Initial Velocity"].default_value = True
        na[CFG].inputs["Velocity Type"].default_value = "Constant"
        na[CFG].inputs["Velocity"].default_value = (10.0, 0.0, 1.0)
        nb[F].inputs["Scatter Points"].default_value = 40
        nb[F].inputs["Primary Strength"].default_value = 0.6
        nb[S].inputs["Start Asleep"].default_value = True
        for node in (na[S], nb[S]):
            node.inputs["End Frame"].default_value = 40
        alone = sim.bake_many(bpy.context, [b_])[0]
        both = sim.bake_many(bpy.context, [a, b_])
        c.set(wall_moved_alone=alone.moved, wall_moved_when_hit=both[1].moved)
        c.check("objects_collide_in_one_simulation", alone.moved == 0 and both[1].moved >= 5 and sim.is_baked(a) and sim.is_baked(b_),
                [alone.moved, both[1].moved])
        old = (na[S].inputs["Cache"].default_value, nb[S].inputs["Cache"].default_value)
        counts = T.datablock_counts()
        real, calls = sim._write_site, [0]

        def second_fails(*args, **kw):
            calls[0] += 1
            if calls[0] == 2:
                raise RuntimeError("injected while writing the second object")
            return real(*args, **kw)
        sim._write_site = second_fails
        try:
            sim.bake_many(bpy.context, [a, b_])
            raised = False
        except RuntimeError:
            raised = True
        finally:
            sim._write_site = real
        after = T.datablock_counts()
        c.check("failed_write_undoes_everything", raised and (na[S].inputs["Cache"].default_value, nb[S].inputs["Cache"].default_value) == old
                and after == counts and played(a, 20) < 1e-4, {k: after[k] - counts[k] for k in after if after[k] != counts[k]})
        # the wiring of the trees is as it was (reading the inputs rewires for a moment)
        gout = next(x for x in ta.nodes if x.bl_idname == "NodeGroupOutput")
        c.check("node_trees_left_as_they_were", gout.inputs[0].links[0].from_node == na[S] and len(ta.links) == 8, len(ta.links))
    except Exception:
        c.error()
    c.done()



# ---------------------------------------------------------------- pieces that are modelled, selections, painted groups
def brick_wall(name, cols=12, rows=10, size=(0.5, 0.25, 0.25), gap=0.0):
    """Bricks in running bond, each a loose part. `gap`: every brick is made smaller by this, on all sides half of it."""
    import bmesh
    bm = bmesh.new()
    column = []
    for j in range(rows):
        shift = 0.5 * size[0] if j % 2 else 0.0
        for i in range(cols):
            for v in bmesh.ops.create_cube(bm, size=1.0)["verts"]:
                v.co.x = (v.co.x * (size[0] - gap) / size[0] + 0.5 + i) * size[0] - cols * size[0] / 2 + shift
                v.co.y = v.co.y * (size[1] - gap)
                v.co.z = (v.co.z * (size[2] - gap) / size[2] + 0.5 + j) * size[2]
                column.append(i)
    me = bpy.data.meshes.new(name)
    bm.to_mesh(me)
    bm.free()
    ob = T.add_object(name, me)
    stay = ob.vertex_groups.new(name="Stay")        # both ends of the wall
    for v in me.vertices:
        stay.add([v.index], 1.0 if column[v.index] < 2 or column[v.index] >= cols - 2 else 0.0, "REPLACE")
    return ob


def box_contacts(em, reach):
    """{(a, b): area} for pieces that are boxes: the faces of a and b are closer than `reach` and overlap."""
    n = em.n_pieces
    lo, hi = np.full((n, 3), np.inf), np.full((n, 3), -np.inf)
    np.minimum.at(lo, em.piece, em.co)
    np.maximum.at(hi, em.piece, em.co)
    out = {}
    for a in range(n):
        over = np.minimum(hi[a], hi[a + 1:]) - np.maximum(lo[a], lo[a + 1:])     # below zero: a gap of that size
        for k, o in enumerate(over):
            apart = [x for x in range(3) if o[x] < 1e-5]
            if len(apart) == 1 and o[apart[0]] > -reach:
                rest = [x for x in range(3) if x != apart[0]]
                out[(a, a + 1 + k)] = float(o[rest[0]] * o[rest[1]])
    return out


def per_piece(ob, name):
    bpy.context.view_layer.update()
    em = core.EvalMesh(ob)
    return em, em.per_piece(name)


ASM, RULES, SEL = nodes_rbd.KIND_ASSEMBLE, nodes_rbd.KIND_CONSTRAINTS_FROM_RULES, nodes_rbd.KIND_SELECT

if wanted("pieces"):
    c = REP.case("pieces")
    try:
        import time
        # ---- RBD Assemble: the loose parts of a model are the pieces
        fresh(50)
        wall = brick_wall("Bricks")
        mod, tree, n = chain(wall, ASM, RULES, CFG, S)
        n[S].inputs["End Frame"].default_value = 50
        gout = next(x for x in tree.nodes if x.bl_idname == "NodeGroupOutput")
        tree.links.new(n[ASM].outputs["Geometry"], gout.inputs[0])
        bpy.context.view_layer.update()
        em = core.EvalMesh(wall)
        centres = em.piece_centroids()
        c.check("no_node_warnings", len(mod.node_warnings) == 0, [w.message for w in mod.node_warnings][:3])
        c.check("every_brick_is_a_piece", em.n_pieces == 120 and em.has_pieces and not em.inside.any()
                and float(np.abs(em.pivot_attr - centres[em.piece]).max()) < 1e-5 and float(np.abs(em.proxy_co - em.co).max()) == 0.0,
                em.n_pieces)
        tree.links.new(n[ASM].outputs["Proxy Geometry"], gout.inputs[0])
        bpy.context.view_layer.update()
        c.check("assemble_gives_proxy_geometry", core.EvalMesh(wall).n_pieces == 120)

        # ---- RBD Constraints From Rules: glue between pieces that touch
        expect = box_contacts(em, 0.02)
        t = time.perf_counter()
        pairs, strength = graph.constraints(wall, mod, n[S])
        seconds = time.perf_counter() - t
        got = {(a, b): area for a, b, _, area in pairs}
        c.set(bricks=em.n_pieces, bonds=len(got), expected_bonds=len(expect), constraints_s=round(seconds, 3))
        c.check("one_edge_per_pair", len(got) == len(pairs))
        c.check("touching_bricks_are_glued", set(got) == set(expect), [len(set(got) - set(expect)), len(set(expect) - set(got))])
        if set(got) == set(expect):
            rel = np.array([got[k] / expect[k] - 1.0 for k in expect])
            c.set(contact_area_error_median=round(float(np.median(np.abs(rel))), 3), contact_area_error_worst=round(float(np.abs(rel).max()), 3))
            # the areas are counted from scattered points: right on average, a rough number for one contact
            c.check("contact_areas_are_about_right", abs(float(rel.mean())) < 0.05 and float(np.median(np.abs(rel))) < 0.2,
                    [round(float(rel.mean()), 3), round(float(np.median(np.abs(rel))), 3)])
            anchors = {(a, b): point for a, b, point, _ in pairs}
            off = max(abs(float(anchors[k][2] - max(em.co[em.piece == k[0]][:, 2].min(), em.co[em.piece == k[1]][:, 2].min())))
                      for k in expect if abs(centres[k[0]][2] - centres[k[1]][2]) > 0.1)
            c.check("anchors_are_where_the_bricks_touch", off < 0.01, round(off, 4))
        n[RULES].inputs["Scale by Contact Area"].default_value = False
        n[RULES].inputs["Strength"].default_value = 3.0
        pairs, strength = graph.constraints(wall, mod, n[S])
        c.check("strength_is_set", len(strength) == len(expect) and float(np.abs(strength - 3.0).max()) < 1e-5)

        # bricks with mortar gaps of 1 cm: glued only when the search radius reaches across
        gappy = brick_wall("Gappy", gap=0.01)
        gappy.location.x = 20.0
        mod2, tree2, n2 = chain(gappy, ASM, RULES, S)
        bpy.context.view_layer.update()
        n2[RULES].inputs["Search Radius"].default_value = 0.005
        short = graph.constraints(gappy, mod2, n2[S])[0]
        n2[RULES].inputs["Search Radius"].default_value = 0.02
        far = {(a, b) for a, b, _, _ in graph.constraints(gappy, mod2, n2[S])[0]}
        c.set(bonds_across_gaps=[len(short), len(far)])
        c.check("search_radius_decides_across_gaps", len(short) == 0 and far == set(expect), [len(short), len(far ^ set(expect))])
        bpy.data.objects.remove(gappy)

        # ---- RBD Select: selections as fields, wired into RBD Configure
        sel = tree.nodes.new("GeometryNodeGroup")
        sel.node_tree = nodes_rbd.select()
        tree.links.new(sel.outputs["Selection"], n[CFG].inputs["Selection"])
        n[CFG].inputs["Set Active"].default_value = True
        n[CFG].inputs["Active"].default_value = False
        tree.links.new(n[CFG].outputs["Geometry"], gout.inputs[0])

        def chosen(**values):
            for name, value in values.items():
                sel.inputs[name].default_value = value
            return per_piece(wall, "active")[1] < 0.5
        low = chosen(Type="Below Height", Height=0.01)
        c.check("select_below_height", int(low.sum()) == 12 and bool((centres[low][:, 2] < 0.2).all()), int(low.sum()))
        box = chosen(Type="Box", Center=(0.0, 0.0, 1.25), Size=(2.0, 1.0, 1.0))
        want = (np.abs(centres[:, 0]) <= 1.0) & (np.abs(centres[:, 2] - 1.25) <= 0.5)
        c.check("select_box", np.array_equal(box, want) and 5 < int(box.sum()) < 60, [int(box.sum()), int(want.sum())])
        ball = chosen(Type="Sphere", Center=(0.0, 0.0, 1.25), Radius=0.8)
        want = np.linalg.norm(centres - np.array([0.0, 0.0, 1.25]), axis=1) <= 0.8
        c.check("select_sphere", np.array_equal(ball, want) and 5 < int(ball.sum()) < 60, [int(ball.sum()), int(want.sum())])
        ends = chosen(Type="Attribute", Attribute="Stay")
        want = (centres[:, 0] < -2.0) | (centres[:, 0] > 2.0 - 1e-6)
        c.check("select_vertex_group", int(ends.sum()) == 40 and bool((np.abs(centres[ends][:, 0]) > 1.9).all()), int(ends.sum()))
        c.check("select_invert", int(chosen(Invert=True).sum()) == 80)
        sel.inputs["Invert"].default_value = False

        # ---- baked: the bottom row is held, the wall is glued and stands; without glue a blast takes it apart
        chosen(Type="Below Height", Height=0.01)
        tree.links.new(n[S].outputs["Geometry"], gout.inputs[0])
        res = sim.bake_many(bpy.context, [wall])[0]
        c.set(anchored=res.anchored, glue=res.glue, moved=res.moved, bake_s=round(res.seconds, 2))
        c.check("modelled_pieces_bake", res.pieces == 120 and res.anchored == 12 and res.glue == len(expect) and res.moved == 0,
                [res.pieces, res.anchored, res.glue, res.moved])
        c.check("playback_matches_cache", max(played(wall, k) for k in (0, 20, 49)) < 1e-4)
        sim.free_cache(wall)

        # ---- what collides is the Proxy Geometry that arrives at the solver: with shapes that float 10 cm
        # above the bricks, the bricks come to rest 10 cm deep in the ground
        fresh(40)
        wall = brick_wall("Bricks", cols=4, rows=1)
        mod, tree, n = chain(wall, ASM, S)
        n[S].inputs["End Frame"].default_value = 40
        plain = sim.bake_many(bpy.context, [wall])[0]
        rise_plain = float((sim.read_cache(wall)[0][-1] - sim.read_cache(wall)[2])[:, 2].mean())
        sim.free_cache(wall)
        lower = tree.nodes.new("GeometryNodeSetPosition")
        lower.inputs["Offset"].default_value = (0.0, 0.0, 0.1)
        tree.links.new(n[ASM].outputs["Proxy Geometry"], lower.inputs["Geometry"])
        tree.links.new(lower.outputs["Geometry"], n[S].inputs["Proxy Geometry"])
        sim.bake_many(bpy.context, [wall])
        rise = float((sim.read_cache(wall)[0][-1] - sim.read_cache(wall)[2])[:, 2].mean())
        c.set(rise_with_own_shapes_m=round(rise_plain, 4), rise_with_raised_proxy_m=round(rise, 4))
        c.check("proxy_geometry_is_what_collides", abs(rise_plain) < 0.005 and abs(rise + 0.1) < 0.01, [round(rise_plain, 4), round(rise, 4)])
        for link in list(n[S].inputs["Proxy Geometry"].links):
            tree.links.remove(link)
        sim.free_cache(wall)
        sim.bake_many(bpy.context, [wall])
        rise = float((sim.read_cache(wall)[0][-1] - sim.read_cache(wall)[2])[:, 2].mean())
        c.check("without_proxy_the_pieces_collide", abs(rise) < 0.005, round(rise, 4))

        # ---- a painted vertex group survives RBD Material Fracture (Keep Vertex Group)
        fresh(30)
        slab = T.add_object("Slab", T.box("Slab", (4.0, 0.4, 2.0), (0.0, 0.0, 1.0)))
        left = slab.vertex_groups.new(name="Left")
        for v in slab.data.vertices:
            left.add([v.index], 1.0 if v.co.x < 0.0 else 0.0, "REPLACE")      # fades from 1 at the left end to 0 at the right
        mod, tree, n = chain(slab, F, CFG, S)
        n[F].inputs["Scatter Points"].default_value = 60
        n[F].inputs["Keep Vertex Group"].default_value = "Left"
        sel = tree.nodes.new("GeometryNodeGroup")
        sel.node_tree = nodes_rbd.select()
        sel.inputs["Type"].default_value = "Attribute"
        sel.inputs["Attribute"].default_value = "Left"
        tree.links.new(sel.outputs["Selection"], n[CFG].inputs["Selection"])
        n[CFG].inputs["Set Active"].default_value = True
        n[CFG].inputs["Active"].default_value = False
        gout = next(x for x in tree.nodes if x.bl_idname == "NodeGroupOutput")
        tree.links.new(n[CFG].outputs["Geometry"], gout.inputs[0])
        em, active = per_piece(slab, "active")
        held = active < 0.5
        x = em.piece_centroids()[:, 0]
        c.set(pieces=em.n_pieces, held_by_painted_group=int(held.sum()))
        c.check("no_node_warnings_fracture", len(mod.node_warnings) == 0, [w.message for w in mod.node_warnings][:3])
        c.check("painted_group_survives_the_fracture", bool(held[x < -0.4].all()) and not held[x > 0.4].any() and 15 < int(held.sum()) < 45,
                [int(held.sum()), em.n_pieces])
        tree.links.new(n[S].outputs["Geometry"], gout.inputs[0])
        res = sim.bake_many(bpy.context, [slab])[0]
        c.check("held_pieces_arrive_at_the_solver", res.anchored == int(held.sum()), [res.anchored, int(held.sum())])
    except Exception:
        c.error()
    c.done()



# ---------------------------------------------------------------- Blender's force fields; old files
def wind(strength, direction_x=True):
    """A Wind field blowing along world +X (a wind blows along the local Z of its object)."""
    import math
    bpy.ops.object.effector_add(type="WIND", location=(0.0, 0.0, 0.0), rotation=(0.0, math.pi / 2, 0.0))
    ob = bpy.context.object
    ob.field.strength = strength
    ob.field.flow = 0.0          # the wind pushes with its strength, whatever the speed of the piece
    ob.select_set(False)
    return ob


def floating_box(frames=24):
    """A box in eight pieces with nothing acting on it: no gravity, no ground, no damping, no glue."""
    fresh(frames)
    box = T.add_object("Box", T.box("Box", (1.0, 1.0, 1.0), (0.0, 0.0, 5.0)))
    mod, tree, n = chain(box, F, CFG, S)
    n[F].inputs["Scatter Points"].default_value = 8
    n[F].inputs["Constraints"].default_value = False
    for name, value in (("End Frame", frames), ("Ground Plane", False), ("Gravity", (0.0, 0.0, 0.0)),
                        ("Linear Damping", 0.0), ("Angular Damping", 0.0)):
        n[S].inputs[name].default_value = value
    return box, mod, tree, n


def drift(ob):
    """How the pieces moved as a whole: where their centre of mass ends up relative to where it started, its
    acceleration over the last frames, the number of pieces, their total mass. (The pieces of a box touch
    each other, and light ones are pushed harder than heavy ones: they jostle. What the field does to all of
    them together does not depend on that.)"""
    pos, quat, piv, start = sim.read_cache(ob)
    mass = sim.rest_pieces(ob)[0].piece_volumes() * 100.0
    centre = (pos * mass[None, :, None]).sum(1) / mass.sum()
    steps = np.diff(centre, axis=0)
    fps = bpy.context.scene.render.fps
    accel = (steps[-1] - steps[-7]) / 6.0 * fps * fps
    return centre[-1] - centre[0], accel, len(mass), float(mass.sum())


if wanted("forces"):
    c = REP.case("forces")
    try:
        fps, frames, strength = 24.0, 24, 60.0
        box, mod, tree, n = floating_box(frames)
        field = wind(strength)
        res = sim.bake_many(bpy.context, [box])[0]
        d, accel, count, total = drift(box)
        # what Blender's rigid bodies do with a field: every body feels strength / frame rate newtons
        felt = float(accel[0]) * total / count
        c.set(pieces=res.pieces, fields=res.fields, force_felt_per_piece_n=round(felt, 4), strength_over_fps=round(strength / fps, 4),
              drift_m=[round(float(x), 4) for x in d])
        c.check("field_is_reported", res.fields == 1 and any("force field" in note for note in res.notes), res.notes)
        c.check("wind_pushes_along_its_direction", float(d[0]) > 0.05 and float(np.abs(d[1:]).max()) < 0.01 * float(d[0]),
                [round(float(x), 5) for x in d])
        c.check("force_is_strength_over_frame_rate", abs(felt / (strength / fps) - 1.0) < 0.02, round(felt / (strength / fps), 4))
        sim.free_cache(box)

        n[S].inputs["Field Weight"].default_value = 2.0
        sim.bake_many(bpy.context, [box])
        c.check("field_weight_scales_the_force", abs(float(drift(box)[0][0]) / float(d[0]) - 2.0) < 0.02,
                round(float(drift(box)[0][0]) / float(d[0]), 4))
        sim.free_cache(box)
        n[S].inputs["Field Weight"].default_value = 1.0

        n[S].inputs["Force Fields"].default_value = False
        off = sim.bake_many(bpy.context, [box])[0]
        c.check("force_fields_can_be_switched_off", off.fields == 0 and float(np.abs(drift(box)[0]).max()) < 1e-4,
                float(np.abs(drift(box)[0]).max()))
        sim.free_cache(box)
        n[S].inputs["Force Fields"].default_value = True

        # only the fields of one collection
        some = bpy.data.collections.new("Fields")
        bpy.context.scene.collection.children.link(some)
        n[S].inputs["Limit To"].default_value = some
        left_out = sim.bake_many(bpy.context, [box])[0]
        without = float(np.abs(drift(box)[0]).max())
        sim.free_cache(box)
        some.objects.link(field)
        inside = sim.bake_many(bpy.context, [box])[0]
        c.check("effector_collection_limits_the_fields", left_out.fields == 0 and without < 1e-4 and inside.fields == 1
                and abs(float(drift(box)[0][0]) / float(d[0]) - 1.0) < 0.01, [left_out.fields, without, inside.fields])
        sim.free_cache(box)
        n[S].inputs["Limit To"].default_value = None

        # ---- an initial velocity and a field at the same time: the two motions add up
        n[CFG].inputs["Set Initial Velocity"].default_value = True
        n[CFG].inputs["Velocity Type"].default_value = "Constant"
        n[CFG].inputs["Velocity"].default_value = (0.0, 0.0, 3.0)
        sim.bake_many(bpy.context, [box])
        both = drift(box)[0]
        sim.free_cache(box)
        n[S].inputs["Force Fields"].default_value = False
        sim.bake_many(bpy.context, [box])
        only_v = drift(box)[0]
        sim.free_cache(box)
        n[S].inputs["Force Fields"].default_value = True
        c.set(velocity_and_field_m=[round(float(x), 4) for x in both], velocity_only_m=[round(float(x), 4) for x in only_v],
              field_only_m=[round(float(x), 4) for x in d])
        # Upwards exactly what the velocity alone gives. Sideways what the wind alone gives in one frame less:
        # a piece with an initial velocity is moved by it for one frame before the solver, and the fields, take over.
        share = float(both[0]) / float(d[0])
        c.set(wind_share_with_velocity=round(share, 4))
        c.check("velocity_and_field_add_up", abs(float(only_v[2]) - 3.0 * (frames - 1) / fps) < 0.005
                and abs(float(both[2]) - float(only_v[2])) < 0.002 and abs(float(both[1])) < 0.002 and 0.90 < share < 0.94,
                [round(float(both[2] - only_v[2]), 5), round(share, 4)])
        n[CFG].inputs["Set Initial Velocity"].default_value = False

        # ---- a collider that is a force field as well pushes once, not twice
        colliders = bpy.data.collections.new("Colliders")
        bpy.context.scene.collection.children.link(colliders)
        plate = T.add_object("Plate", T.box("Plate", (0.5, 0.5, 0.1), (30.0, 0.0, 0.0)))
        bpy.context.scene.collection.objects.unlink(plate)
        colliders.objects.link(plate)
        bpy.context.view_layer.objects.active = plate
        plate.select_set(True)
        bpy.ops.object.forcefield_toggle()
        plate.select_set(False)
        plate.field.type, plate.field.strength, plate.field.flow = "WIND", strength, 0.0
        plate.rotation_euler = field.rotation_euler
        bpy.data.objects.remove(field)
        n[S].inputs["Collision Objects"].default_value = colliders
        sim.bake_many(bpy.context, [box])
        once = float(drift(box)[0][0]) / float(d[0])
        c.check("collider_with_a_field_pushes_once", abs(once - 1.0) < 0.02, round(once, 4))
        c.check("users_field_object_is_left_alone", plate.field.type == "WIND" and plate.rigid_body is None
                and [col.name for col in plate.users_collection] == ["Colliders"])
        sim.free_cache(box)

        # ---- Start Asleep: a field wakes the pieces (as it does with Blender's own rigid bodies)
        n[S].inputs["Start Asleep"].default_value = True
        asleep = sim.bake_many(bpy.context, [box])[0]
        c.set(moved_when_asleep_in_a_field=asleep.moved)
        c.check("a_field_wakes_sleeping_pieces", asleep.moved == asleep.pieces and any("wakes" in note for note in asleep.notes), asleep.moved)

        # ---- one piece alone: the force acts on its centre (it does not start to turn), and not before the
        # piece is handed to the solver (Set Activation)
        box, mod, tree, n = floating_box(frames)
        n[F].inputs["Scatter Points"].default_value = 1
        wind(strength)
        n[CFG].inputs["Set Activation"].default_value = True
        n[CFG].inputs["Activation Type"].default_value = "At Time"
        n[CFG].inputs["Delay"].default_value = 0.5                     # 12 frames
        alone = sim.bake_many(bpy.context, [box])[0]
        pos, quat, piv, start = sim.read_cache(box)
        x = pos[:, 0, 0] - piv[0, 0]
        turned = float(np.abs(quat[:, 0] - quat[0, 0]).max())
        steps = np.diff(x)
        felt = float((steps[-1] - steps[-5]) / 4.0 * fps * fps) * float(sim.rest_pieces(box)[0].piece_volumes()[0] * 100.0)
        c.set(single_piece_force_n=round(felt, 4), held_until_frame=int(np.argmax(np.abs(x) > 1e-7)) + 1)
        c.check("a_field_does_not_turn_a_piece", alone.pieces == 1 and turned < 1e-5 and abs(felt / (strength / fps) - 1.0) < 0.01,
                [alone.pieces, turned, round(felt, 4)])
        # held for 12 frames, then 12 frames in the wind from rest: 0.5 * a * t^2 = 0.5 * 0.025 * 0.25 = 3.1 mm.
        # (Before pieces were held as "not Dynamic", the force piled up while they were held: 9 to 70 mm.)
        c.check("a_held_piece_does_not_feel_the_field", float(np.abs(x[:12]).max()) < 1e-7 and 0.0028 < float(x[-1]) < 0.0034,
                [float(np.abs(x[:12]).max()), round(float(x[-1]), 5)])

        # ---- a spin without a velocity (the w attribute, written here by a plain Store Named Attribute node):
        # the piece turns in place at that rate
        box, mod, tree, n = floating_box(frames)
        n[F].inputs["Scatter Points"].default_value = 1
        n[S].inputs["Force Fields"].default_value = False
        store = tree.nodes.new("GeometryNodeStoreNamedAttribute")
        store.data_type, store.domain = "FLOAT_VECTOR", "POINT"
        store.inputs["Name"].default_value = "w"
        store.inputs["Value"].default_value = (0.0, 0.0, 2.0)
        tree.links.new(n[F].outputs["Geometry"], store.inputs["Geometry"])
        tree.links.new(store.outputs["Geometry"], n[CFG].inputs["Geometry"])
        sim.bake_many(bpy.context, [box])
        pos, quat, piv, start = sim.read_cache(box)
        dots = np.abs(np.sum(quat[10:20, 0] * quat[11:21, 0], axis=1))
        rate = float(np.mean(2.0 * np.arccos(np.clip(dots, 0.0, 1.0)))) * fps
        c.set(spin_only_rate_rad_s=round(rate, 4), spin_only_drift_m=round(float(np.abs(pos[-1, 0] - piv[0]).max()), 5))
        c.check("a_spin_without_a_velocity_is_given", abs(rate / 2.0 - 1.0) < 0.05 and float(np.abs(pos[-1, 0] - piv[0]).max()) < 1e-3,
                [round(rate, 4), float(np.abs(pos[-1, 0] - piv[0]).max())])
    except Exception:
        c.error()
    c.done()


# ---------------------------------------------------------------- RBD Connected Faces / RBD Disconnected Faces
CF, DF = nodes_rbd.KIND_CONNECTED_FACES, nodes_rbd.KIND_DISCONNECTED_FACES


def faces_of(ob):
    """The evaluated mesh of `ob` as numpy, in the object's own space: positions, piece per point, the faces
    (first corner, corner count, point of every corner, face of every corner) and the attributes the two nodes
    read and write (None when missing)."""
    dg = bpy.context.evaluated_depsgraph_get()
    me = ob.evaluated_get(dg).to_mesh()
    nv, nf, nl = len(me.vertices), len(me.polygons), len(me.loops)
    m = {"co": np.empty(nv * 3, np.float32), "start": np.empty(nf, np.int32), "count": np.empty(nf, np.int32),
         "vert": np.empty(nl, np.int32)}
    me.vertices.foreach_get("co", m["co"])
    me.polygons.foreach_get("loop_start", m["start"])
    me.polygons.foreach_get("loop_total", m["count"])
    me.loops.foreach_get("vertex_index", m["vert"])
    m["co"] = m["co"].reshape(-1, 3).astype(np.float64)
    for key, name, n, dtype, width in (("piece", "piece_id", nv, np.int32, 1), ("inside", "inside", nf, bool, 1),
                                       ("rest", "rbd_rest", nv, np.float32, 3), ("fid", "test_fid", nf, np.int32, 1),
                                       ("paired", nodes_rbd.ATTR_CONNECTED, nl, bool, 1),
                                       ("partner", nodes_rbd.ATTR_CONNECTED_PIECE, nl, np.int32, 1),
                                       ("d0", nodes_rbd.ATTR_CONNECTED_DIST, nl, np.float32, 1),
                                       ("c0", nodes_rbd.ATTR_CONNECTED_CENTRE, nl, np.float32, 1),
                                       ("target", nodes_rbd.ATTR_CONNECTED_TARGET, nf, np.int32, 1),
                                       ("disconnected", "disconnected", nf, bool, 1)):
        a = me.attributes.get(name)
        m[key] = None
        if a is not None:
            m[key] = np.empty(n * width, dtype)
            a.data.foreach_get("value" if width == 1 else "vector", m[key])
            if width > 1:
                m[key] = m[key].reshape(-1, width).astype(np.float64)
    ob.evaluated_get(dg).to_mesh_clear()
    m["face"] = np.repeat(np.arange(nf), m["count"])
    m["face_piece"] = m["piece"][m["vert"][m["start"]]] if m["piece"] is not None else np.zeros(nf, np.int32)
    return m


def face_paired(m):
    return np.logical_and.reduceat(m["paired"], m["start"]) if len(m["start"]) else np.zeros(0, bool)


def face_centres(m, co=None):
    co = m["co"] if co is None else co
    return np.add.reduceat(co[m["vert"]], m["start"]) / m["count"][:, None]


def piece_trees(m, co=None, by_target=True):
    """One BVH tree per piece: the reference for "nearest point on piece p". Made of the faces marked as possible
    partners (rbd_connected_target), or of all faces of the piece."""
    from mathutils.bvhtree import BVHTree
    co = m["co"] if co is None else co
    verts = [tuple(v) for v in co]
    polys = {}
    for f in range(len(m["start"])):
        if by_target:
            if m["target"] is None or m["target"][f] <= 0:
                continue
            p = int(m["target"][f]) - 1
        else:
            p = int(m["face_piece"][f])
        polys.setdefault(p, []).append(m["vert"][m["start"][f]:m["start"][f] + m["count"][f]].tolist())
    return {p: BVHTree.FromPolygons(verts, ps) for p, ps in polys.items()}


def near(tree, p):
    return tree.find_nearest(p)[3] if tree is not None else None


def connected_reference(m, mode, reach=0.002, inside_only=True):
    """RBD Connected Faces redone with BVH trees: on the flat shape (rbd_rest) find the nearest other piece, pair a
    face when all its corners touch their partner and its centre is covered by one of them; measure the rest
    distances on the real shape. Returns (faces whose pairing differs, corners whose partner is not a nearest
    other piece, worst error of the stored distances, faces whose target mark is wrong)."""
    flat = m["rest"] if m["rest"] is not None else m["co"]
    eligible = np.ones(len(m["start"]), bool) if not inside_only else m["inside"].copy()
    want_target = np.where(eligible, m["face_piece"] + 1, 0)
    bad_targets = int((m["target"] != want_target).sum())
    trees, real = piece_trees(m, flat), piece_trees(m)
    centre, real_centre = face_centres(m, flat), face_centres(m)
    wrong_faces, not_nearest, worst = [], 0, 0.0
    for f in range(len(m["start"])):
        own = int(m["face_piece"][f])
        corners = range(m["start"][f], m["start"][f] + m["count"][f])
        ok_all, covered = bool(eligible[f]), False
        for l in corners:
            p = flat[m["vert"][l]]
            search = centre[f] if mode == "Faces" else p + 0.2 * (centre[f] - p)
            dist = {q: t.find_nearest(search)[3] for q, t in trees.items() if q != own}
            best = min(dist, key=dist.get) if dist else None
            q = int(m["partner"][l])
            if m["paired"][l] and (q not in dist or dist[q] > dist[best] + 1e-6):
                not_nearest += 1
            chosen = q if (q in dist and best is not None and dist[q] <= dist[best] + 1e-6) else best
            slack = min(1e-6 * (1.0 + float(np.linalg.norm(p))), 0.1 * reach + 1e-6)
            if chosen is None or near(trees[chosen], p) > reach + slack:
                ok_all = False
            elif near(trees[chosen], centre[f]) <= reach + slack:
                covered = True
            if m["paired"][l] and q in real:
                worst = max(worst, abs(near(real[q], m["co"][m["vert"][l]]) - float(m["d0"][l])))
                want_c = near(real[q], real_centre[f]) if near(trees[q], centre[f]) <= reach + slack else -1.0
                worst = max(worst, abs(want_c - float(m["c0"][l])))
        node = m["paired"][corners.start:corners.stop]
        if bool(node.all()) != (ok_all and covered) or bool(node.any()) != bool(node.all()):
            wrong_faces.append(f)
    return wrong_faces, not_nearest, worst, bad_targets


def disconnected_reference(m, threshold):
    """RBD Disconnected Faces redone with BVH trees: (disconnected per face, connected per face, corners within
    1e-5 of the threshold, where float rounding may decide either way)."""
    trees, centre = piece_trees(m), face_centres(m)
    nf = len(m["start"])
    apart, paired, marginal = np.zeros(nf, bool), np.zeros(nf, bool), 0
    for f in range(nf):
        corners = range(m["start"][f], m["start"][f] + m["count"][f])
        if not m["paired"][corners.start:corners.stop].all():
            continue
        paired[f] = True
        cover = []
        for l in corners:
            t = trees.get(int(m["partner"][l]))
            if t is None:
                apart[f] = True
                continue
            g = near(t, m["co"][m["vert"][l]]) - float(m["d0"][l])
            marginal += abs(g - threshold) < 1e-5
            apart[f] |= g > threshold
            if m["c0"][l] >= 0.0:
                cover.append(near(t, centre[f]) - float(m["c0"][l]))
        if cover:
            marginal += sum(abs(g - threshold) < 1e-5 for g in cover)
            apart[f] |= all(g > threshold for g in cover)
    return paired & apart, paired & ~apart, marginal


def blocks(name, specs):
    """Boxes (piece_id, size, centre) in one mesh, each modelled apart, no inside attribute."""
    import bmesh
    pieces = []

    def f(bm):
        for piece, size, centre in specs:
            made = bmesh.ops.create_cube(bm, size=1.0)
            bmesh.ops.scale(bm, vec=size, verts=made["verts"])
            bmesh.ops.translate(bm, vec=centre, verts=made["verts"])
            pieces.extend([piece] * len(made["verts"]))
    me = T.mesh_from_bmesh(name, f)
    me.attributes.new("piece_id", "INT", "POINT").data.foreach_set("value", np.array(pieces, np.int32))
    return me


def two_boxes(gap):
    """Two unit cubes side by side, `gap` apart, modelled as separate pieces (piece_id 0 and 1, no inside)."""
    return blocks("Pair", [(0, (1.0, 1.0, 1.0), (-0.5 - gap / 2, 0.0, 0.0)), (1, (1.0, 1.0, 1.0), (0.5 + gap / 2, 0.0, 0.0))])


def face_at(m, piece, point):
    """The face of `piece` whose centre is at `point`."""
    d = np.linalg.norm(face_centres(m) - np.array(point), axis=1)
    d[m["face_piece"] != piece] = np.inf
    return int(np.argmin(d)) if d.min() < 1e-4 else None


def pipeline(ob, cf_inputs, middle=None, df_inputs=None):
    """Group Input -> RBD Connected Faces -> [middle(tree, socket) -> socket] -> RBD Disconnected Faces -> Group Output."""
    tree = bpy.data.node_groups.new("Faces " + ob.name, "GeometryNodeTree")
    tree.interface.new_socket("Geometry", in_out="INPUT", socket_type="NodeSocketGeometry")
    tree.interface.new_socket("Geometry", in_out="OUTPUT", socket_type="NodeSocketGeometry")
    gin, gout = tree.nodes.new("NodeGroupInput"), tree.nodes.new("NodeGroupOutput")
    cf, df = tree.nodes.new("GeometryNodeGroup"), tree.nodes.new("GeometryNodeGroup")
    cf.node_tree, df.node_tree = nodes_rbd.connected_faces(), nodes_rbd.disconnected_faces()
    tree.links.new(gin.outputs[0], cf.inputs["Geometry"])
    sock = cf.outputs["Geometry"]
    if middle is not None:
        sock = middle(tree, sock)
    tree.links.new(sock, df.inputs["Geometry"])
    tree.links.new(df.outputs["Geometry"], gout.inputs[0])
    for node, values in ((cf, cf_inputs), (df, df_inputs or {})):
        for k, v in values.items():
            node.inputs[k].default_value = v
    mod = ob.modifiers.new("RBD", "NODES")
    mod.node_group = tree
    return mod, tree, cf, df


def of_piece(tree, piece):
    """A selection field: the points of one piece."""
    named = tree.nodes.new("GeometryNodeInputNamedAttribute")
    named.data_type = "INT"
    named.inputs["Name"].default_value = "piece_id"
    cmp = tree.nodes.new("FunctionNodeCompare")
    cmp.data_type, cmp.operation = "INT", "EQUAL"
    tree.links.new(named.outputs["Attribute"], cmp.inputs[0])
    cmp.inputs[1].default_value = piece
    return cmp


def mover(piece):
    """middle(): moves one piece, as the solver would. Returns (middle, the Set Position node)."""
    holder = {}

    def middle(tree, sock):
        sp = tree.nodes.new("GeometryNodeSetPosition")
        tree.links.new(sock, sp.inputs["Geometry"])
        tree.links.new(of_piece(tree, piece).outputs[0], sp.inputs["Selection"])
        holder["node"] = sp
        return sp.outputs["Geometry"]
    return middle, holder


def interface(group):
    items = [it for it in group.interface.items_tree if it.item_type == "SOCKET"]
    return [it.name for it in items if it.in_out == "INPUT"], [it.name for it in items if it.in_out == "OUTPUT"]


if wanted("faces"):
    c = REP.case("faces")
    try:
        import time
        fresh(60)
        ins, outs = interface(nodes_rbd.connected_faces())
        c.check("connected_faces_interface", ins == ["Geometry", "Constraint Geometry", "Proxy Geometry", "Selection",
                                                     "Inside Faces Only", "Mode", "Max Pairing Distance"]
                and outs == ["Geometry", "Constraint Geometry", "Proxy Geometry"], [ins, outs])
        ins, outs = interface(nodes_rbd.disconnected_faces())
        c.check("disconnected_faces_interface", ins == ["Geometry", "Selection", "Distance Threshold", "Mode",
                                                        "Disconnected Attribute", "Constant Topology"]
                and outs == ["Geometry"], [ins, outs])

        # a glass pane hit by a ball, as in Examples/04_glass, but with glue that holds where the ball did not pass
        pane = T.add_object("Glass", T.box("Glass", (3.0, 0.05, 2.0), (0.0, 0.0, 1.0)))
        mod, tree, n = chain(pane, F, CF, S, DF)
        # every face gets a number of its own, so that what a delete leaves can be compared face by face
        fid = tree.nodes.new("GeometryNodeStoreNamedAttribute")
        fid.data_type, fid.domain = "INT", "FACE"
        fid.inputs["Name"].default_value = "test_fid"
        tree.links.new(tree.nodes.new("GeometryNodeInputIndex").outputs[0], fid.inputs["Value"])
        tree.links.new(n[F].outputs["Geometry"], fid.inputs["Geometry"])
        tree.links.new(fid.outputs["Geometry"], n[CF].inputs["Geometry"])
        for name, v in {"Material Type": "Glass", "Impact Point": (0.3, 0.0, 1.2), "Radial Crack Number": 16,
                        "Concentric Crack Number": 6, "Impact Spread": 2.2, "Primary Strength": 1.0,
                        "Strength Variance": 0.6}.items():
            n[F].inputs[name].default_value = v
        n[S].inputs["End Frame"].default_value = 60
        n[S].inputs["Start Asleep"].default_value = True
        col = bpy.data.collections.new("Colliders")
        bpy.context.scene.collection.children.link(col)
        ball = bpy.data.objects.new("Ball", T.icosphere("Ball", 0.22))
        col.objects.link(ball)
        ball.location = (0.3, -6.0, 1.2)
        ball.keyframe_insert("location", frame=1)
        ball.location = (0.3, 6.0, 1.2)
        ball.keyframe_insert("location", frame=16)
        n[S].inputs["Collision Objects"].default_value = col

        show(tree, n[F], "Geometry")
        before = faces_of(pane)
        show(tree, n[F], "Constraint Geometry")
        bonds_before = len(edges_of(pane)[0])
        t0 = time.perf_counter()
        show(tree, n[CF], "Geometry")
        cf_seconds = time.perf_counter() - t0
        rest = faces_of(pane)
        c.check("no_node_warnings", len(mod.node_warnings) == 0, [w.message for w in mod.node_warnings][:3])
        show(tree, n[CF], "Constraint Geometry")
        c.check("constraints_pass_through", len(edges_of(pane)[0]) == bonds_before, bonds_before)
        show(tree, n[CF], "Geometry")
        c.check("geometry_left_alone", np.array_equal(rest["co"], before["co"]) and np.array_equal(rest["vert"], before["vert"])
                and np.array_equal(rest["piece"], before["piece"]))
        inside_f = rest["inside"]
        paired_f = face_paired(rest)
        c.set(pieces=int(rest["piece"].max()) + 1, faces=len(inside_f), inside_faces=int(inside_f.sum()),
              paired_faces=int(paired_f.sum()), connected_faces_seconds=round(cf_seconds, 3),
              worst_rest_distance=float(rest["d0"][rest["paired"]].max()))
        c.check("every_inside_face_paired_at_rest", np.array_equal(paired_f, inside_f),
                [int((inside_f & ~paired_f).sum()), int((paired_f & ~inside_f).sum())])
        c.check("unpaired_corners_say_so", bool((rest["partner"][~rest["paired"]] == -1).all())
                and bool((rest["d0"][~rest["paired"]] == 0.0).all()) and bool((rest["c0"][~rest["paired"]] == -1.0).all()))
        c.check("rest_distances_tiny", float(rest["d0"][rest["paired"]].max()) < 1e-5)
        for mode_name in ("Faces", "Face Corners"):
            n[CF].inputs["Mode"].default_value = mode_name
            m = faces_of(pane)
            wrong, not_nearest, worst, bad_targets = connected_reference(m, mode_name)
            c.check(f"{mode_name.lower().replace(' ', '_')}_mode_matches_reference",
                    not wrong and not_nearest == 0 and worst < 1e-5 and bad_targets == 0, [len(wrong), not_nearest, worst, bad_targets])
        c.set(face_corners_mode_paired_faces=int(face_paired(m).sum()))
        n[CF].inputs["Mode"].default_value = "Faces"

        # before the bake the solver plays the pieces where they lie: nothing has come apart
        show(tree, n[DF], "Geometry")
        for mode_name, faces_left in (("Create Attribute", len(inside_f)), ("Delete Connected", int((~inside_f).sum())),
                                      ("Delete Disconnected", len(inside_f))):
            n[DF].inputs["Mode"].default_value = mode_name
            m = faces_of(pane)
            ok = len(m["start"]) == faces_left and len(mod.node_warnings) == 0
            if mode_name == "Create Attribute":
                ok = ok and m["disconnected"] is not None and not m["disconnected"].any()
            if mode_name == "Delete Connected":
                ok = ok and not m["inside"].any()
            c.check("unbaked_" + mode_name.lower().replace(" ", "_"), ok, [len(m["start"]), faces_left])

        # the bake: the frozen pieces carry the pairing; compare every frame with the reference
        res = sim.bake_many(bpy.context, [pane])[0]
        c.set(baked_pieces=res.pieces, bake_seconds=round(res.seconds, 2))
        n[DF].inputs["Mode"].default_value = "Create Attribute"
        history, mismatches, marginal, seconds = [], 0, 0, []
        for frame in range(1, 61):
            t0 = time.perf_counter()
            bpy.context.scene.frame_set(frame)
            m = faces_of(pane)
            seconds.append(time.perf_counter() - t0)
            ref_apart, together, edge = disconnected_reference(m, 0.002)
            marginal += edge
            mismatches += int((m["disconnected"] != ref_apart).sum())
            history.append(m["disconnected"].copy())
        history = np.array(history)
        reconnected = int(((history[:-1]) & ~history[1:]).any(0).sum())
        c.set(disconnected_by_frame={f: int(history[f - 1].sum()) for f in (1, 8, 16, 30, 45, 60)},
              faces_that_reconnect=reconnected, worst_frame_seconds=round(max(seconds), 4), corners_at_the_threshold=marginal)
        c.check("matches_reference_after_bake", mismatches == 0, mismatches)
        c.check("nothing_apart_on_the_first_frame", not history[0].any(), int(history[0].sum()))
        c.check("ball_opens_the_pane", history[-1].sum() > 50 and history[-1].sum() < paired_f.sum() - 20,
                [int(history[-1].sum()), int(paired_f.sum())])
        c.check("few_faces_flicker", reconnected <= 0.05 * paired_f.sum(), reconnected)
        # what the two delete modes leave, face by face (frame 60)
        ids = set(m["fid"].tolist())
        n[DF].inputs["Mode"].default_value = "Delete Connected"
        left_connected = set(faces_of(pane)["fid"].tolist())
        n[DF].inputs["Mode"].default_value = "Delete Disconnected"
        left_disconnected = set(faces_of(pane)["fid"].tolist())
        c.check("delete_modes_remove_the_right_faces",
                left_connected == ids - set(m["fid"][together].tolist())
                and left_disconnected == ids - set(m["fid"][history[-1]].tolist()),
                [len(left_connected), len(left_disconnected), len(ids)])

        # Alembic takes what the viewport shows, frame by frame: the faces appear in the file as they do here
        # (hidden ones are in the file too, shrunk to a point: see the case cut_faces_export)
        from Extension import export
        n[DF].inputs["Mode"].default_value = "Delete Connected"
        shown = {}
        for frame in (1, 60):
            bpy.context.scene.frame_set(frame)
            shown[frame] = len(faces_of(pane)["start"])
        path = os.path.join(OUT, "faces_glass.abc")
        export.export_alembic(bpy.context, pane, path)
        before_import = set(bpy.data.objects)
        bpy.ops.wm.alembic_import(filepath=path, as_background_job=False)
        abc = next(o for o in bpy.data.objects if o not in before_import and o.type == "MESH")
        in_file = {}
        for frame in (1, 60):
            bpy.context.scene.frame_set(frame)
            in_file[frame] = int(sum(p.area > 1e-12 for p in abc.evaluated_get(bpy.context.evaluated_depsgraph_get()).data.polygons))
        bpy.data.objects.remove(abc)
        c.check("alembic_carries_the_faces", in_file == shown and shown[1] < shown[60], [shown, in_file])

        # the threshold: 0 opens at least as many, a huge one none
        n[DF].inputs["Mode"].default_value = "Create Attribute"
        counts = {}
        for thr in (0.0, 0.002, 0.02, 100.0):
            n[DF].inputs["Distance Threshold"].default_value = thr
            counts[thr] = int(faces_of(pane)["disconnected"].sum())
        n[DF].inputs["Distance Threshold"].default_value = 0.002
        c.set(disconnected_at_frame_60_by_threshold=counts)
        c.check("threshold_orders_the_count", counts[0.0] >= counts[0.002] >= counts[0.02] >= counts[100.0] == 0, counts)
        n[DF].inputs["Selection"].default_value = False
        c.check("selection_off_marks_nothing", not faces_of(pane)["disconnected"].any())
        n[DF].inputs["Selection"].default_value = True
        n[DF].inputs["Disconnected Attribute"].default_value = "opened"
        dg = bpy.context.evaluated_depsgraph_get()
        me = pane.evaluated_get(dg).to_mesh()
        c.check("attribute_name_is_used", "opened" in me.attributes and "disconnected" not in me.attributes)
        pane.evaluated_get(dg).to_mesh_clear()
        n[DF].inputs["Disconnected Attribute"].default_value = "disconnected"

        # missing data: a warning, and the geometry passes through untouched
        n[DF].inputs["Mode"].default_value = "Delete Connected"
        tree.links.new(n[F].outputs["Geometry"], n[DF].inputs["Geometry"])
        m = faces_of(pane)
        warn = [w.message for w in mod.node_warnings]
        c.check("without_connected_faces_warns_and_passes", len(m["start"]) == len(inside_f)
                and any("RBD Connected Faces" in w for w in warn), [len(m["start"]), warn])
        tree.links.new(n[S].outputs["Geometry"], n[DF].inputs["Geometry"])
        show(tree, n[CF], "Geometry")
        gin = next(x for x in tree.nodes if x.bl_idname == "NodeGroupInput")
        tree.links.new(gin.outputs[0], n[CF].inputs["Geometry"])
        m = faces_of(pane)
        warn = [w.message for w in mod.node_warnings]
        c.check("without_pieces_warns_and_pairs_nothing", m["paired"] is not None and not m["paired"].any()
                and any("piece_id" in w for w in warn), warn)

        # ---- small scenes with a known answer (pieces modelled apart: Inside Faces Only off)
        def scene(name, specs, cf_inputs, middle=None, df_inputs=None):
            ob = T.add_object(name, blocks(name, specs))
            return (ob, *pipeline(ob, {"Inside Faces Only": False, **cf_inputs}, middle, df_inputs))

        def connected_only(ob, cf):
            """Show the output of Connected Faces itself."""
            tree = cf.id_data
            gout = next(x for x in tree.nodes if x.bl_idname == "NodeGroupOutput")
            tree.links.new(cf.outputs["Geometry"], gout.inputs[0])
            return faces_of(ob)

        # the gap decides
        for gap, reach, want in ((0.0, 0.001, 2), (0.0005, 0.001, 2), (0.003, 0.001, 0), (0.003, 0.005, 2)):
            ob = T.add_object("Pair", two_boxes(gap))
            mod2, tree2, cf2, df2 = pipeline(ob, {"Inside Faces Only": False, "Max Pairing Distance": reach})
            got = int(face_paired(connected_only(ob, cf2)).sum())
            c.check(f"modelled_apart_gap_{gap}_reach_{reach}", got == want and len(mod2.node_warnings) == 0,
                    [got, want, [w.message for w in mod2.node_warnings]])
            if gap == 0.0 and reach == 0.001:
                cf2.inputs["Inside Faces Only"].default_value = True
                m = faces_of(ob)
                c.check("inside_only_without_inside_warns", not m["paired"].any()
                        and any("inside" in w.message for w in mod2.node_warnings), [w.message for w in mod2.node_warnings])
            bpy.data.objects.remove(ob)

        # geometry far away does not widen the pairing distance near by
        ob, mod2, tree2, cf2, df2 = scene("Far", [(0, (1, 1, 1), (-0.5025, 0, 0)), (1, (1, 1, 1), (0.5025, 0, 0)),
                                                  (2, (0.1, 0.1, 0.1), (5000.0, 0, 0))], {"Max Pairing Distance": 0.001})
        got = int(face_paired(connected_only(ob, cf2)).sum())
        c.check("far_geometry_does_not_widen_the_reach", got == 0, got)
        bpy.data.objects.remove(ob)

        # the same pair 5 km from the object's origin (in its own coordinates): a 5 mm gap stays a gap
        for gap, want in ((0.005, 0), (0.0, 2)):
            half = 0.5 + gap / 2
            ob, mod2, tree2, cf2, df2 = scene("FarPair", [(0, (1, 1, 1), (5000.0 - half, 0, 0)), (1, (1, 1, 1), (5000.0 + half, 0, 0))], {})
            got = int(face_paired(connected_only(ob, cf2)).sum())
            c.check(f"far_from_the_origin_gap_{gap}", got == want, [got, want])
            bpy.data.objects.remove(ob)

        # the selection is a field on the faces as they are, not on the flat shape: two boxes moved up 1 cm after
        # rbd_rest was written; Selection = Position Z > 5 mm takes in the two faces where they touch (z = 1 cm)
        me = blocks("Up", [(0, (1, 1, 1), (0, 0, -0.5)), (1, (1, 1, 1), (0, 0, 0.5))])
        co = np.empty(len(me.vertices) * 3, np.float32)
        me.vertices.foreach_get("co", co)
        me.attributes.new("rbd_rest", "FLOAT_VECTOR", "POINT").data.foreach_set("vector", co)
        co = co.reshape(-1, 3)
        co[:, 2] += 0.01
        me.vertices.foreach_set("co", co.ravel())
        me.update()
        ob = T.add_object("Up", me)
        mod2, tree2, cf2, df2 = pipeline(ob, {"Inside Faces Only": False})
        xyz = tree2.nodes.new("ShaderNodeSeparateXYZ")
        tree2.links.new(tree2.nodes.new("GeometryNodeInputPosition").outputs[0], xyz.inputs[0])
        above = tree2.nodes.new("FunctionNodeCompare")
        above.data_type, above.operation = "FLOAT", "GREATER_THAN"
        tree2.links.new(xyz.outputs["Z"], above.inputs[0])
        above.inputs[1].default_value = 0.005
        tree2.links.new(above.outputs[0], cf2.inputs["Selection"])
        m = connected_only(ob, cf2)
        touching = [face_at(m, 0, (0, 0, 0.01)), face_at(m, 1, (0, 0, 0.01))]
        paired = face_paired(m)
        c.check("selection_is_read_on_the_faces_as_they_are", None not in touching and all(paired[f] for f in touching)
                and int(paired.sum()) == 2, [touching, int(paired.sum())])
        bpy.data.objects.remove(ob)

        # a plate resting on a frame: the four corners touch, the middle is open: the plate's face stays
        frame = [(0, (1, 1, 0.1), (0, 0, 0.05)), (1, (0.1, 1, 0.1), (-0.45, 0, -0.05)), (1, (0.1, 1, 0.1), (0.45, 0, -0.05)),
                 (1, (0.8, 0.1, 0.1), (0, -0.45, -0.05)), (1, (0.8, 0.1, 0.1), (0, 0.45, -0.05))]
        for mode_name in ("Faces", "Face Corners"):
            ob, mod2, tree2, cf2, df2 = scene("Frame", frame, {"Mode": mode_name})
            m = connected_only(ob, cf2)
            under = face_at(m, 0, (0, 0, 0))
            tops = [face_at(m, 1, p) for p in ((-0.45, 0, 0), (0.45, 0, 0), (0, -0.45, 0), (0, 0.45, 0))]
            paired = face_paired(m)
            c.check(f"open_middle_is_not_paired_{mode_name.lower().replace(' ', '_')}",
                    under is not None and not paired[under] and all(t is not None and paired[t] for t in tops)
                    and int(paired.sum()) == 4, [under, tops, int(paired.sum())])
            bpy.data.objects.remove(ob)

        # a plate on a slab with a hole off to the side. The slab slides: the corners stay on it, but the hole
        # comes under the middle of the plate. A small slide that keeps the middle covered is not a crack.
        slab = [(0, (1, 1, 0.1), (0, 0, 0.05)), (1, (2.2, 1, 0.1), (-0.4, 0, -0.05)), (1, (0.2, 1, 0.1), (1.4, 0, -0.05)),
                (1, (0.6, 0.2, 0.1), (1.0, -0.4, -0.05)), (1, (0.6, 0.2, 0.1), (1.0, 0.4, -0.05))]
        middle, held = mover(1)
        ob, mod2, tree2, cf2, df2 = scene("Slab", slab, {}, middle)
        got = {}
        for shift in (0.0, -0.1, -1.0):
            held["node"].inputs["Offset"].default_value = (shift, 0.0, 0.0)
            m = faces_of(ob)
            got[shift] = bool(m["disconnected"][face_at(m, 0, (0, 0, 0))])
        c.check("hole_under_the_middle_opens_the_face", got == {0.0: False, -0.1: False, -1.0: True}, got)
        bpy.data.objects.remove(ob)

        # a face under two pieces: Face Corners pairs it with both, and it opens when either of them leaves
        t_face = [(0, (2, 1, 0.1), (0, 0, -0.05)), (1, (1, 1, 0.1), (-0.5, 0, 0.05)), (2, (1, 1, 0.1), (0.5, 0, 0.05))]
        for mode_name, want_paired in (("Faces", False), ("Face Corners", True)):
            middle, held = mover(2)
            ob, mod2, tree2, cf2, df2 = scene("Two", t_face, {"Mode": mode_name}, middle)
            m = faces_of(ob)
            top = face_at(m, 0, (0, 0, 0))
            corners = slice(m["start"][top], m["start"][top] + m["count"][top])
            partners = sorted(m["partner"][corners].tolist())
            ok = bool(face_paired(m)[top]) == want_paired and (partners == [1, 1, 2, 2] or not want_paired)
            if want_paired:
                opened = {}
                for k, (piece, lift) in enumerate(((2, 0.0), (2, 0.05), (1, 0.05))):
                    tree2.links.new(of_piece(tree2, piece).outputs[0], held["node"].inputs["Selection"])
                    held["node"].inputs["Offset"].default_value = (0.0, 0.0, lift)
                    opened[f"piece {piece} up {lift}"] = bool(faces_of(ob)["disconnected"][top])
                ok = ok and list(opened.values()) == [False, True, True]
                c.set(face_under_two_pieces=opened)
            c.check(f"face_under_two_pieces_{mode_name.lower().replace(' ', '_')}", ok, [bool(face_paired(m)[top]), partners])
            bpy.data.objects.remove(ob)

        # two pieces wider than the face meet over its centre (Face Corners: both cover it). Sliding together
        # along the face, one leaves the centre and the other takes over: the face stays covered. Lifted: open
        wide = [(0, (1, 1, 0.1), (0, 0, -0.05)), (1, (2, 1, 0.1), (-1, 0, 0.05)), (2, (2, 1, 0.1), (1, 0, 0.05))]
        middle, held = mover(1)
        ob, mod2, tree2, cf2, df2 = scene("Share", wide, {"Mode": "Face Corners"}, middle)
        named = tree2.nodes.new("GeometryNodeInputNamedAttribute")
        named.data_type = "INT"
        named.inputs["Name"].default_value = "piece_id"
        both = tree2.nodes.new("FunctionNodeCompare")
        both.data_type, both.operation = "INT", "GREATER_EQUAL"
        tree2.links.new(named.outputs["Attribute"], both.inputs[0])
        both.inputs[1].default_value = 1
        tree2.links.new(both.outputs[0], held["node"].inputs["Selection"])
        m = faces_of(ob)
        top = face_at(m, 0, (0, 0, 0))
        corners = slice(m["start"][top], m["start"][top] + m["count"][top])
        state = {"partners": sorted(m["partner"][corners].tolist()), "centre_covered_by": int((m["c0"][corners] >= 0).sum())}
        for move in ((0.0, 0.0, 0.0), (-0.02, 0.0, 0.0), (0.0, 0.0, 0.05)):
            held["node"].inputs["Offset"].default_value = move
            state[str(move)] = bool(faces_of(ob)["disconnected"][top])
        c.check("shared_centre_slides_without_opening", state == {"partners": [1, 1, 2, 2], "centre_covered_by": 4,
                str((0.0, 0.0, 0.0)): False, str((-0.02, 0.0, 0.0)): False, str((0.0, 0.0, 0.05)): True}, state)
        bpy.data.objects.remove(ob)

        # a piece removed after the solver, and a plain cube joined in where it was: the cube must not pass for
        # the removed piece, so the face that touched it is open
        def remove_and_join(tree, sock):
            gone = tree.nodes.new("GeometryNodeDeleteGeometry")
            tree.links.new(sock, gone.inputs["Geometry"])
            tree.links.new(of_piece(tree, 0).outputs[0], gone.inputs["Selection"])
            cube = tree.nodes.new("GeometryNodeMeshCube")
            put_back = tree.nodes.new("GeometryNodeTransform")
            put_back.inputs["Translation"].default_value = (-0.5, 0.0, 0.0)
            tree.links.new(cube.outputs[0], put_back.inputs["Geometry"])
            join = tree.nodes.new("GeometryNodeJoinGeometry")
            tree.links.new(gone.outputs[0], join.inputs[0])
            tree.links.new(put_back.outputs[0], join.inputs[0])
            return join.outputs[0]
        ob = T.add_object("Pair", two_boxes(0.0))
        mod2, tree2, cf2, df2 = pipeline(ob, {"Inside Faces Only": False}, remove_and_join)
        m = faces_of(ob)
        face = face_at(m, 1, (0, 0, 0))
        c.check("joined_cube_does_not_stand_in_for_a_piece", face is not None and bool(m["disconnected"][face])
                and int(m["disconnected"].sum()) == 1 and len(m["start"]) == 12, [face, int(m["disconnected"].sum()), len(m["start"])])
        bpy.data.objects.remove(ob)

        # one of the stored attributes gone: a warning, nothing deleted
        def drop(tree, sock):
            rm = tree.nodes.new("GeometryNodeRemoveAttribute")
            rm.inputs["Name"].default_value = nodes_rbd.ATTR_CONNECTED_PIECE
            tree.links.new(sock, rm.inputs["Geometry"])
            return rm.outputs[0]
        def drop_and_mark(tree, sock):
            mark = tree.nodes.new("GeometryNodeStoreNamedAttribute")
            mark.data_type, mark.domain = "BOOLEAN", "FACE"
            mark.inputs["Name"].default_value = "disconnected"
            mark.inputs["Value"].default_value = True
            tree.links.new(drop(tree, sock), mark.inputs["Geometry"])
            return mark.outputs[0]
        got = {}
        for mode_name in ("Create Attribute", "Delete Connected", "Delete Disconnected"):
            ob = T.add_object("Pair", two_boxes(0.0))
            mod2, tree2, cf2, df2 = pipeline(ob, {"Inside Faces Only": False}, drop_and_mark, {"Mode": mode_name})
            m = faces_of(ob)
            warned = any("RBD Connected Faces" in w.message for w in mod2.node_warnings)
            got[mode_name] = [len(m["start"]), m["disconnected"] is not None and bool(m["disconnected"].all()), warned]
            bpy.data.objects.remove(ob)
        c.check("a_missing_attribute_warns_and_changes_nothing", all(v == [12, True, True] for v in got.values()), got)

        # rough cut faces (Detail): both sides are paired on their flat shape, every inside face pairs
        for points, amplitude in ((200, 0.02), (200, 0.05)):
            wall = T.add_object("Rough", T.box("Rough", (4.0, 0.4, 2.0), (0.0, 0.0, 1.0)))
            mod2, tree2, n2 = chain(wall, F, CF)
            for k, v in {"Scatter Points": points, "Detail": True, "Noise Amplitude": amplitude}.items():
                n2[F].inputs[k].default_value = v
            bpy.context.view_layer.update()
            m = faces_of(wall)
            paired = face_paired(m)
            c.set(**{f"detail_{amplitude}_rest_distance_worst": float(m["d0"][m["paired"]].max())})
            c.check(f"detail_{amplitude}_every_inside_face_pairs", np.array_equal(paired, m["inside"]),
                    [int((m["inside"] & ~paired).sum()), int((paired & ~m["inside"]).sum()), int(m["inside"].sum())])
            bpy.data.objects.remove(wall)
    except Exception:
        c.error()
    c.done()


# ---------------------------------------------------------------- the cut faces in the three exports
def face_table(ob):
    """The evaluated faces of `ob` as numpy: centre, area, material name, the test's face number (fid), whether
    the face is paired / marked disconnected, the corner normals and where each face's corners start."""
    dg = bpy.context.evaluated_depsgraph_get()
    oe = ob.evaluated_get(dg)
    me = oe.to_mesh()
    nf, nl = len(me.polygons), len(me.loops)
    t = {"centre": np.empty(nf * 3, np.float32), "area": np.empty(nf, np.float32), "mat": np.empty(nf, np.int32),
         "start": np.empty(nf, np.int32), "count": np.empty(nf, np.int32), "normal": np.empty(nl * 3, np.float32),
         "verts": len(me.vertices), "vert": np.empty(nl, np.int32)}
    me.polygons.foreach_get("center", t["centre"])
    me.polygons.foreach_get("area", t["area"])
    me.polygons.foreach_get("material_index", t["mat"])
    me.polygons.foreach_get("loop_start", t["start"])
    me.polygons.foreach_get("loop_total", t["count"])
    me.loops.foreach_get("vertex_index", t["vert"])
    me.corner_normals.foreach_get("vector", t["normal"])
    t["centre"], t["normal"] = t["centre"].reshape(-1, 3).astype(np.float64), t["normal"].reshape(-1, 3)
    names = [m.name.split(".")[0] if m is not None else "" for m in me.materials]   # an importer may add .001
    t["name"] = np.array([names[i] if i < len(names) else "" for i in t["mat"].tolist()], dtype=object)
    for key, name, n, dtype in (("fid", "test_fid", nf, np.int32), ("disconnected", "disconnected", nf, bool),
                                ("paired_corner", nodes_rbd.ATTR_CONNECTED, nl, bool)):
        a = me.attributes.get(name)
        t[key] = None
        if a is not None:
            t[key] = np.empty(n, dtype)
            a.data.foreach_get("value", t[key])
    t["paired"] = np.logical_and.reduceat(t["paired_corner"], t["start"]) if t["paired_corner"] is not None and nf else None
    oe.to_mesh_clear()
    return t


def same_faces(want_centre, want_name, got_centre, got_name):
    """Two sets of faces matched by their centres: (count difference, largest distance either way, faces whose
    nearest partner has another material)."""
    from mathutils import kdtree

    def tree(points):
        kd = kdtree.KDTree(len(points))
        for i, p in enumerate(points):
            kd.insert(p, i)
        kd.balance()
        return kd
    if len(want_centre) == 0 or len(got_centre) == 0:
        return abs(len(want_centre) - len(got_centre)), 0.0, 0
    kw, kg = tree(want_centre), tree(got_centre)
    far, wrong = 0.0, 0
    for i, p in enumerate(want_centre):
        _, j, d = kg.find(p)
        far = max(far, d)
        wrong += want_name[i] != got_name[j]
    for p in got_centre:
        far = max(far, kw.find(p)[2])
    return abs(len(want_centre) - len(got_centre)), far, wrong


if wanted("cut_faces_export"):
    c = REP.case("cut_faces_export")
    try:
        import time
        from Extension import export
        fresh(60)
        scene = bpy.context.scene
        # the glass pane of the faces case (four faces there part and close again), with an outer and an inside
        # material; names without spaces, which Alembic face sets keep as they are
        pane = T.add_object("Glass", T.box("Glass", (3.0, 0.05, 2.0), (0.0, 0.0, 1.0)))
        outer, inner = bpy.data.materials.new("GlassOuter"), bpy.data.materials.new("GlassInner")
        pane.data.materials.append(outer)
        mod, tree, n = chain(pane, F, CF, S, DF)
        fid = tree.nodes.new("GeometryNodeStoreNamedAttribute")
        fid.data_type, fid.domain = "INT", "FACE"
        fid.inputs["Name"].default_value = "test_fid"
        tree.links.new(tree.nodes.new("GeometryNodeInputIndex").outputs[0], fid.inputs["Value"])
        tree.links.new(n[F].outputs["Geometry"], fid.inputs["Geometry"])
        tree.links.new(fid.outputs["Geometry"], n[CF].inputs["Geometry"])
        for name, v in {"Material Type": "Glass", "Impact Point": (0.3, 0.0, 1.2), "Radial Crack Number": 16,
                        "Concentric Crack Number": 6, "Impact Spread": 2.2, "Primary Strength": 1.0,
                        "Strength Variance": 0.6, "Assign Inside Material": True, "Inside Material": inner}.items():
            n[F].inputs[name].default_value = v
        n[S].inputs["End Frame"].default_value = 60
        n[S].inputs["Start Asleep"].default_value = True
        col = bpy.data.collections.new("Colliders")
        scene.collection.children.link(col)
        ball = bpy.data.objects.new("Ball", T.icosphere("Ball", 0.22))
        col.objects.link(ball)
        ball.location = (0.3, -6.0, 1.2)
        ball.keyframe_insert("location", frame=1)
        ball.location = (0.3, 6.0, 1.2)
        ball.keyframe_insert("location", frame=16)
        n[S].inputs["Collision Objects"].default_value = col
        CT = n[DF].inputs["Constant Topology"]
        c.check("constant_topology_off_by_default", CT.default_value is False)
        sim.bake_many(bpy.context, [pane])
        cache, rest_ob, pieces, frames, start = sim.cache_info(pane)[:5]

        # ---- what the viewport says, frame by frame (Create Attribute): the reference for everything below
        n[DF].inputs["Mode"].default_value = "Create Attribute"
        hist, every = [], []
        for k in range(frames):
            scene.frame_set(start + k)
            t = face_table(pane)
            hist.append(t["disconnected"])
            every.append(t)
        hist = np.array(hist)
        paired = every[0]["paired"]
        nf = len(paired)
        first = np.where(hist.any(0), hist.argmax(0), frames)
        opens_want = np.where(paired, first, 0)
        reclosed = int((paired & (hist[:-1] & ~hist[1:]).any(0)).sum())
        never = paired & ~hist.any(0)
        c.set(faces=nf, paired_faces=int(paired.sum()), never_apart=int(never.sum()), faces_that_close_again=reclosed,
              materials=sorted(set(every[0]["name"].tolist())))
        c.check("both_materials_on_the_pieces", sorted(set(every[0]["name"].tolist())) == ["GlassInner", "GlassOuter"])

        # ---- Constant Topology in the viewport: the faces Delete ... leaves, drawn the same; the others shrunk
        def by_fid(t, which):
            """centres, materials and corner normals of the faces `which`, ordered by fid"""
            idx = np.flatnonzero(which)
            idx = idx[np.argsort(t["fid"][idx])]
            corners = np.concatenate([np.arange(t["start"][i], t["start"][i] + t["count"][i]) for i in idx]) if len(idx) else np.zeros(0, int)
            return t["fid"][idx], t["centre"][idx], t["name"][idx], t["normal"][corners]
        topo, problems, worst_pos, worst_angle = set(), [], 0.0, 0.0
        for mode_name in ("Delete Connected", "Delete Disconnected"):
            n[DF].inputs["Mode"].default_value = mode_name
            for k in (0, 8, 16, 30, frames - 1):
                scene.frame_set(start + k)
                CT.default_value = False
                ref = face_table(pane)
                CT.default_value = True
                got = face_table(pane)
                topo.add((len(got["area"]), got["verts"], got["vert"].tobytes()))
                shown = got["area"] > 1e-12
                f_ref, c_ref, n_ref, nrm_ref = by_fid(ref, np.ones(len(ref["area"]), bool))
                f_got, c_got, n_got, nrm_got = by_fid(got, shown)
                if not np.array_equal(f_ref, f_got) or list(n_ref) != list(n_got):
                    problems.append([mode_name, k, len(f_ref), len(f_got)])
                    continue
                worst_pos = max(worst_pos, float(np.abs(c_ref - c_got).max()))
                cos = np.clip(np.sum(nrm_ref * nrm_got, axis=1), -1.0, 1.0)
                worst_angle = max(worst_angle, float(np.degrees(np.arccos(cos)).max()))
                if int((~shown).sum()) != len(paired) - len(f_ref) or float(got["area"][~shown].max(initial=0.0)) > 0.0:
                    problems.append([mode_name, k, "hidden faces", int((~shown).sum())])
        CT.default_value = False
        c.set(constant_topology_worst_position=worst_pos, constant_topology_worst_normal_degrees=round(worst_angle, 4))
        c.check("constant_topology_draws_what_delete_draws", not problems and worst_pos < 1e-6, problems)
        c.check("constant_topology_keeps_the_shading", worst_angle < 0.5, worst_angle)
        c.check("constant_topology_is_one_topology", len(topo) == 1, [x[:2] for x in topo])
        n[DF].inputs["Mode"].default_value = "Create Attribute"
        scene.frame_set(start + 30)
        a = face_table(pane)
        CT.default_value = True
        b = face_table(pane)
        CT.default_value = False
        c.check("constant_topology_leaves_create_attribute_alone", np.array_equal(a["centre"], b["centre"])
                and a["verts"] == b["verts"] and np.array_equal(a["disconnected"], b["disconnected"]))

        # ---- Alembic: every frame read back against the viewport (Delete Connected): faces and their materials
        n[DF].inputs["Mode"].default_value = "Delete Connected"
        path = os.path.join(OUT, "cut_faces.abc")
        counts = T.datablock_counts()
        t0 = time.perf_counter()
        info = export.export_alembic(bpy.context, pane, path)
        c.set(alembic_seconds=round(time.perf_counter() - t0, 2), alembic_mb=round(os.path.getsize(path) / 1e6, 2))
        c.check("alembic_uses_constant_topology_and_puts_it_back", info["constant_topology_nodes"] == 1
                and CT.default_value is False and T.datablock_counts() == counts, info)
        before = set(bpy.data.objects)
        bpy.ops.wm.alembic_import(filepath=path, set_frame_range=False, as_background_job=False)
        abc = next(o for o in bpy.data.objects if o not in before and o.type == "MESH")
        bad, far, sizes, finite = [], 0.0, set(), True
        for k in range(frames):
            scene.frame_set(start + k)
            ref, got = face_table(pane), face_table(abc)
            sizes.add(len(got["area"]))
            finite = finite and bool(np.isfinite(got["normal"]).all())
            shown = got["area"] > 1e-12
            diff, d, wrong = same_faces(ref["centre"], ref["name"], got["centre"][shown], got["name"][shown])
            far = max(far, d)
            if diff or wrong:
                bad.append([k, diff, wrong])
        bpy.data.batch_remove([o for o in bpy.data.objects if o not in before])
        c.set(alembic_faces_in_file=sorted(sizes), alembic_worst_distance=far)
        c.check("alembic_faces_and_materials_on_every_frame", not bad and far < 1e-5, bad[:5])
        c.check("alembic_is_one_topology", len(sizes) == 1, sorted(sizes))
        c.check("alembic_normals_finite", finite)

        # ---- when each face opens, for FBX and VAT: the node's own answer, frame by frame
        t0 = time.perf_counter()
        counts = T.datablock_counts()
        rv = export.Reveal(bpy.context, pane)
        c.set(reveal_seconds=round(time.perf_counter() - t0, 3), reveal=rv.summary())
        c.check("reveal_leaves_nothing", T.datablock_counts() == counts,
                {k: v - counts[k] for k, v in T.datablock_counts().items() if v != counts[k]})
        c.check("reveal_is_the_first_frame_apart", np.array_equal(rv.opens, opens_want),
                int((rv.opens != opens_want).sum()))
        c.check("reveal_counts_faces_that_close_again", rv.reclosed == reclosed and reclosed > 0, [rv.reclosed, reclosed])
        c.check("follows_the_viewport", export.wants_reveal(pane))
        n[DF].inputs["Mode"].default_value = "Create Attribute"
        c.check("not_without_delete_connected", not export.wants_reveal(pane))
        n[DF].inputs["Mode"].default_value = "Delete Connected"
        n[DF].inputs["Distance Threshold"].default_value = 0.02
        c.check("threshold_from_the_node", abs(export.Reveal(bpy.context, pane).threshold - 0.02) < 1e-9)
        n[DF].inputs["Distance Threshold"].default_value = 0.002
        # what an export must show on cache frame k: unpaired faces, and paired ones from the frame they first open
        def expected(k, dropped=None):
            t = every[k]
            keep = ~paired | (first <= k)
            if dropped is not None:
                keep &= ~dropped
            return t["centre"][keep], t["name"][keep]

        # ---- FBX: a bone per piece and frame of opening, scaled from 0 to 1
        def fbx_faces(path, check_every, dropped=None):
            before = set(bpy.data.objects)
            bpy.ops.import_scene.fbx(filepath=path, anim_offset=0.0)
            mesh = next(o for o in bpy.data.objects if o not in before and o.type == "MESH")
            arm = next(o for o in bpy.data.objects if o not in before and o.type == "ARMATURE")
            out = {"bones": [b.name for b in arm.data.bones], "groups": [len(v.groups) for v in mesh.data.vertices],
                   "faces": len(mesh.data.polygons), "bad": [], "far": 0.0}
            for k in check_every:
                scene.frame_set(start + k)
                got = face_table(mesh)
                shown = got["area"] > 1e-10
                want_c, want_n = expected(k, dropped)
                diff, d, wrong = same_faces(want_c, want_n, got["centre"][shown], got["name"][shown])
                out["far"] = max(out["far"], d)
                if diff or wrong or float(got["area"][~shown].max(initial=0.0)) > 1e-10:
                    out["bad"].append([k, diff, wrong])
            bpy.data.batch_remove([o for o in bpy.data.objects if o not in before])
            return out
        path = os.path.join(OUT, "cut_faces.fbx")
        counts = T.datablock_counts()
        t0 = time.perf_counter()
        info = export.export_fbx(bpy.context, pane, path)
        c.set(fbx_seconds=round(time.perf_counter() - t0, 2), fbx_bones=info["bones"], fbx_reveal_bones=info["reveal_bones"])
        c.check("fbx_leaves_nothing", T.datablock_counts() == counts)
        got = fbx_faces(path, range(frames))
        late = paired & (first > 0) & (first < frames)
        named = [b for b in got["bones"] if "_opens_" in b]
        c.check("fbx_one_bone_per_piece_and_frame", info["bones"] == pieces + 1 + info["reveal_bones"] == len(got["bones"])
                and len(named) == info["reveal_bones"] > 0 and all(int(b.split("_")[-1]) in set(first[late].tolist()) for b in named),
                [info["bones"], len(got["bones"]), len(named)])
        c.check("fbx_every_vertex_on_one_bone", set(got["groups"]) == {1}, sorted(set(got["groups"])))
        c.check("fbx_faces_that_never_open_left_out", got["faces"] == nf - int(never.sum()) and info["faces_never_open"] == int(never.sum()),
                [got["faces"], nf, int(never.sum())])
        c.set(fbx_worst_distance=got["far"])
        c.check("fbx_shows_each_face_from_its_frame", not got["bad"] and got["far"] < 1e-4, got["bad"][:5])
        info = export.export_fbx(bpy.context, pane, os.path.join(OUT, "cut_faces_all.fbx"), reveal=False)
        c.check("fbx_without_reveal_has_every_face", info["bones"] == pieces + 1 and info["reveal_bones"] == 0, info["bones"])
        path = os.path.join(OUT, "cut_faces_merged.fbx")
        info = export.export_fbx(bpy.context, pane, path, merge=True, merge_distance=0.01)
        # merged pieces move as one within the tolerance (1 cm), so the cut faces between them are dropped, also
        # those that part by more than the 2 mm of the node: the gap they would show is not in the export
        inner = export.Merged(pane, 0.01).hidden
        got_m = fbx_faces(path, (0, 16, frames - 1), inner)
        c.set(fbx_merged_bones=info["bones"], fbx_merged_worst_distance=got_m["far"],
              merged_faces_dropped=int(inner.sum()), merged_dropped_faces_that_open=int((inner & paired & (first < frames)).sum()))
        c.check("fbx_merged_shows_the_same_faces", not got_m["bad"] and got_m["far"] < 0.0102,
                [got_m["bad"][:3], got_m["far"]])

        # ---- VAT: v of the lookup UV = -frame on the faces shown from that frame; the shader's rule, redone here
        counts = T.datablock_counts()
        info = export.export_vat(bpy.context, pane, OUT, "cut_faces_vat", "BLENDER")
        c.check("vat_leaves_nothing", T.datablock_counts() == counts)
        with open(info["json"], encoding="utf-8") as fh:
            meta = json.load(fh)
        c.check("vat_json_counts", meta["cut_faces_shown_when_they_open"] == int(late.sum())
                and meta["cut_faces_left_out"] == int(never.sum()) and "-k" in meta["lookup_uv_layer"],
                [meta["cut_faces_shown_when_they_open"], meta["cut_faces_left_out"]])
        w, h = meta["width"], meta["height"]

        def load(name):
            img = bpy.data.images.load(os.path.join(OUT, name))
            img.colorspace_settings.name = "Non-Color"
            a = np.empty(w * h * 4, np.float32)
            img.pixels.foreach_get(a)
            bpy.data.images.remove(img)
            return a.reshape(h, w, 4)
        tp, tr = load(meta["position_texture"]["file"]), load(meta["rotation_texture"]["file"])
        before = set(bpy.data.objects)
        bpy.ops.import_scene.fbx(filepath=os.path.join(OUT, meta["mesh_file"]))
        mesh = next(o for o in bpy.data.objects if o not in before and o.type == "MESH")
        tab = face_table(mesh)
        luv = np.empty(len(mesh.data.loops) * 2, np.float32)
        mesh.data.uv_layers["VAT"].uv.foreach_get("vector", luv)
        luv = luv.reshape(-1, 2)
        co = np.empty(len(mesh.data.vertices) * 3, np.float32)
        mesh.data.vertices.foreach_get("co", co)
        co = co.reshape(-1, 3)
        bpy.data.batch_remove([o for o in bpy.data.objects if o not in before])
        face_of = np.repeat(np.arange(len(tab["area"])), tab["count"])
        v_min = np.minimum.reduceat(luv[:, 1], tab["start"])
        v_max = np.maximum.reduceat(luv[:, 1], tab["start"])
        column = np.floor(luv[:, 0] * w).astype(int)
        real = np.minimum.reduceat(column, tab["start"]) != meta["static_column"]      # not the bounds triangles
        c.check("vat_v_is_one_value_per_face", bool((v_min == v_max).all()))
        values = sorted(set(np.round(-v_min[v_min < 0]).astype(int).tolist()))
        c.check("vat_v_is_minus_the_frame", bool(np.all((v_min == 0.5) | ((v_min < 0) & (v_min == np.round(v_min)))))
                and set(values) == set(first[late].tolist()) and int((v_min < 0).sum()) == int(late.sum()),
                [values[:8], int((v_min < 0).sum()), int(late.sum())])
        c.check("vat_faces_that_never_open_left_out", int(real.sum()) == nf - int(never.sum()), [int(real.sum()), nf])
        bad, far = [], 0.0
        pivot_rest = tp[meta["pivot_row"], column, :3]
        for k in range(frames):
            q = tr[k, column][:, [3, 0, 1, 2]]
            # the corners of the mesh, decoded as HStyleRbdVAT does (vertex position per corner)
            p = tp[k, column, :3] + T.qrot(q, co[tab["vert"]] - pivot_rest)
            centre = np.add.reduceat(p, tab["start"]) / tab["count"][:, None]
            hidden = (v_min < 0) & (k < -v_min)                 # HStyleRbdHideFace in HStyleRbdVAT.hlsl
            keep = real & ~hidden
            want_c, want_n = expected(k)
            diff, d, wrong = same_faces(want_c, want_n, centre[keep], tab["name"][keep])
            far = max(far, d)
            if diff or wrong:
                bad.append([k, diff, wrong])
        c.set(vat_worst_distance=far)
        c.check("vat_shows_each_face_from_its_frame", not bad and far < 1e-3, bad[:5])
        # the URP shader hides the faces in all three passes, with the same rule
        shader = open(os.path.join(T.ROOT, "Unity", "HStyleRbdVAT_URP.shader"), encoding="utf-8").read()
        passes = shader.split("Pass\n")[1:]
        c.check("unity_shader_hides_in_every_pass", len(passes) == 3 and all("HStyleRbdHideFace(" in p for p in passes),
                [p.count("HStyleRbdHideFace(") for p in passes])
    except Exception:
        c.error()
    c.done()

if wanted("upgrade"):
    c = REP.case("upgrade")
    try:
        # a network as a user leaves it: values typed in, a selection wired in, baked
        fresh(30)
        wall = T.add_object("Wall", T.box("Wall", (4.0, 0.4, 2.0), (0.0, 0.0, 3.0)))
        mod, tree, n = chain(wall, F, CLU, CFG, S)
        sel = tree.nodes.new("GeometryNodeGroup")
        sel.node_tree = nodes_rbd.select()
        sel.inputs["Height"].default_value = 2.5
        tree.links.new(sel.outputs["Selection"], n[CFG].inputs["Selection"])
        n[F].inputs["Scatter Points"].default_value = 37
        n[F].inputs["Material Type"].default_value = "Wood"
        n[F].inputs["Impact Point"].default_value = (0.5, 0.0, 1.5)
        n[F].inputs["Detail"].default_value = True
        n[F].inputs["Inside Material"].default_value = bpy.data.materials.new("Inner")
        n[CLU].inputs["Size"].default_value = 0.77
        n[CFG].inputs["Set Active"].default_value = True
        n[CFG].inputs["Active"].default_value = False
        n[S].inputs["End Frame"].default_value = 30
        n[S].inputs["Bullet Substeps"].default_value = 7
        n[S].inputs["Gravity"].default_value = (0.0, 0.0, -4.0)
        res = sim.bake_many(bpy.context, [wall])[0]
        frame20 = None
        bpy.context.scene.frame_set(20)
        frame20 = core.EvalMesh(wall).co.copy()

        def state():
            values = {}
            for node in tree.nodes:
                for sock in node.inputs:
                    if node.bl_idname == "GeometryNodeGroup" and hasattr(sock, "default_value"):
                        v = sock.default_value
                        values[(node.name, sock.name)] = tuple(round(x, 6) for x in v) if hasattr(v, "__len__") and not isinstance(v, str) else v
            links = sorted((l.from_node.name, l.from_socket.name, l.to_node.name, l.to_socket.name) for l in tree.links)
            return values, links
        before_values, before_links = state()
        # every group as an older version would have left it: marked outdated, then brought up to date
        from Extension import nodekit, nodes_fracture, nodes_playback
        groups = [g for g in bpy.data.node_groups if g.get(nodekit.KIND_PROP)]
        for g in groups:
            g[nodekit.VERSION_PROP] = -1
        rebuilt = nodes_rbd.refresh()
        after_values, after_links = state()
        c.set(groups=len(groups), rebuilt=len(rebuilt), values=len(before_values), links=len(before_links))
        c.check("every_group_was_rebuilt", len(rebuilt) == len(groups) >= 7 and all(g.get(nodekit.VERSION_PROP, -1) > 0 for g in groups),
                [len(rebuilt), len(groups)])
        lost = {k: (v, after_values.get(k)) for k, v in before_values.items() if after_values.get(k) != v}
        c.check("typed_values_survive", not lost and len(before_values) > 60, list(lost.items())[:4])
        c.check("wires_survive", after_links == before_links and len(before_links) == 12,
                [len(before_links), len(after_links), [l for l in before_links if l not in after_links][:3]])
        bpy.context.scene.frame_set(20)
        c.check("bake_survives", bool(n[S].inputs["Baked"].default_value) and sim.is_baked(wall)
                and float(np.abs(core.EvalMesh(wall).co - frame20).max()) < 1e-6 and played(wall, 20) < 1e-4)
        again = sim.bake_many(bpy.context, [wall])[0]
        c.check("rebake_after_upgrade", again.pieces == res.pieces and again.anchored == res.anchored and again.frames == 30,
                [again.pieces, res.pieces, again.anchored, res.anchored])
        c.check("refresh_does_nothing_when_up_to_date", nodes_rbd.refresh() == [])

        # Animation on the inputs of the nodes. Blender deletes the F-curves of sockets that are removed, and a
        # rebuild removes them all: the curves have to come back, on the input of the same NAME.
        speed = n[S].inputs["Time Scale"]
        speed.default_value = 1.0
        speed.keyframe_insert("default_value", frame=1)
        speed.default_value = 0.25
        speed.keyframe_insert("default_value", frame=30)
        n[S].inputs["Frame Offset"].driver_add("default_value").driver.expression = "frame * 0.5"

        def curves():
            """{input: what animates it} for the F-curves and drivers of the network."""
            out = {}
            for _, fc in nodekit._animation_curves(tree):
                try:
                    where = tree.path_resolve(fc.data_path.rsplit(".", 1)[0]).name
                except ValueError:
                    where = fc.data_path
                out[where] = fc.driver.expression if fc.driver is not None else [round(fc.evaluate(1), 4), round(fc.evaluate(30), 4)]
            return out

        def picture(frame=12):
            bpy.context.scene.frame_set(frame)
            return core.EvalMesh(wall).co.copy()

        def outdated():
            for g in groups:
                g[nodekit.VERSION_PROP] = -1
        def driven():
            """What the two inputs are when Blender evaluates the network on frames 1 and 30."""
            out = []
            for frame in (1, 30):
                bpy.context.scene.frame_set(frame)
                node = tree.evaluated_get(bpy.context.evaluated_depsgraph_get()).nodes[n[S].name]
                out.append([round(node.inputs["Time Scale"].default_value, 4), round(node.inputs["Frame Offset"].default_value, 4)])
            return out
        want = {"Time Scale": [1.0, 0.25], "Frame Offset": "frame * 0.5"}
        driven_before = driven()
        animated = picture()
        c.check("animation_is_set_up", curves() == want and driven_before == [[1.0, 0.5], [0.25, 15.0]], [curves(), driven_before])
        outdated()
        nodes_rbd.refresh()
        c.check("keyframes_and_drivers_survive", curves() == want, curves())
        c.check("animated_picture_survives", float(np.abs(picture() - animated).max()) < 1e-6)
        c.check("the_curves_drive_the_node", driven() == driven_before, driven())

        # a newer version that adds an input in front of the animated ones: every later input moves down by one
        make_input = nodekit.Builder.input

        def with_one_more(self, name, *args, **kwargs):
            if name == "Time Scale":
                make_input(self, "Brand New", "float", 0.0)
            return make_input(self, name, *args, **kwargs)
        at = list(n[S].inputs).index(n[S].inputs["Time Scale"])
        nodekit.Builder.input = with_one_more
        try:
            outdated()
            nodes_rbd.refresh()
        finally:
            nodekit.Builder.input = make_input
        moved = list(n[S].inputs).index(n[S].inputs["Time Scale"])
        c.set(time_scale_input_number=[at, moved])
        c.check("curves_follow_the_name_of_the_input", moved == at + 1 and curves() == want and driven() == driven_before,
                [at, moved, curves(), driven()])
        c.check("animated_picture_survives_a_new_input", float(np.abs(picture() - animated).max()) < 1e-6)
        # ... and the version after that drops the input again, which someone had animated in the meantime
        n[S].inputs["Brand New"].keyframe_insert("default_value", frame=1)
        outdated()
        nodes_rbd.refresh()
        c.check("a_removed_input_takes_its_curve_along", "Brand New" not in n[S].inputs and curves() == want, curves())
    except Exception:
        c.error()
    c.done()

REP.finish()
