"""Realistic in-memory mock `bpy` module for testing mcp_connector_v2.py outside Blender."""

import os
import sys
import types
from types import SimpleNamespace


class MockCollection(list):
    def get(self, name, default=None):
        for item in self:
            if getattr(item, "name", None) == name:
                return item
        return default

    def __contains__(self, item):
        if isinstance(item, str):
            return self.get(item) is not None
        return super().__contains__(item)

    def remove(self, item, do_unlink=True):
        if item in self:
            super().remove(item)


class MockSocket:
    def __init__(self, name, default_value=None):
        self.name = name
        self.default_value = default_value


class MockInputs(dict):
    def get(self, key, default=None):
        return super().get(key, default)


class MockNode:
    def __init__(self, node_type, name, socket_names=None):
        self.type = node_type
        self.bl_idname = "ShaderNodeBsdfPrincipled" if node_type == "BSDF_PRINCIPLED" else node_type
        self.name = name
        self.location = (0, 0)
        self.select = False
        self.image = None
        names = socket_names or [
            "Base Color",
            "Metallic",
            "Roughness",
            "Transmission Weight",
            "Emission Color",
            "Emission Strength",
            "Scale",
            "Vector",
            "Surface",
        ]
        self.inputs = MockInputs({n: MockSocket(n) for n in names})
        self.outputs = MockInputs({n: MockSocket(n) for n in ("UV", "Color", "BSDF", "Vector")})


class MockNodeList(list):
    def __init__(self, bsdf_variant="4.x"):
        super().__init__()
        self.active = None
        self.bsdf_variant = bsdf_variant

    def get(self, name, default=None):
        for n in self:
            if n.name == name:
                return n
        return default

    def clear(self):
        super().clear()

    def new(self, node_type):
        if node_type == "ShaderNodeBsdfPrincipled":
            if self.bsdf_variant == "3.x":
                names = ["Base Color", "Metallic", "Roughness", "Transmission", "Emission", "Emission Strength"]
            else:
                names = ["Base Color", "Metallic", "Roughness", "Transmission Weight", "Emission Color", "Emission Strength"]
            node = MockNode("BSDF_PRINCIPLED", "Principled BSDF", names)
        elif node_type == "ShaderNodeTexImage":
            node = MockNode("TEX_IMAGE", "Image Texture")
        elif node_type == "ShaderNodeOutputMaterial":
            node = MockNode("OUTPUT_MATERIAL", "Material Output")
        elif node_type == "ShaderNodeMapping":
            node = MockNode("MAPPING", "Mapping")
            node.inputs["Scale"].default_value = [1.0, 1.0, 1.0]
        elif node_type == "ShaderNodeTexCoord":
            node = MockNode("TEX_COORD", "Texture Coordinate")
        else:
            node = MockNode(node_type, node_type)
        self.append(node)
        return node


class MockLinks(list):
    def new(self, from_sock, to_sock):
        self.append((from_sock, to_sock))


class MockMaterial:
    def __init__(self, name, bsdf_variant="4.x"):
        self.name = name
        self.use_nodes = True
        nodes = MockNodeList(bsdf_variant=bsdf_variant)
        nodes.new("ShaderNodeBsdfPrincipled")
        self.node_tree = SimpleNamespace(nodes=nodes, links=MockLinks())


class MockMaterials(MockCollection):
    def __init__(self, bsdf_variant="4.x"):
        super().__init__()
        self.bsdf_variant = bsdf_variant

    def new(self, name):
        mat = MockMaterial(name, bsdf_variant=self.bsdf_variant)
        self.append(mat)
        return mat


class MockMeshData:
    def __init__(self, verts=8, faces=6, has_uv=True):
        self.vertices = [SimpleNamespace(co=[0.0, 0.0, 0.0]) for _ in range(verts)]
        self.polygons = [SimpleNamespace() for _ in range(faces)]
        self.materials = []
        self.uv_layers = ["UVMap"] if has_uv else []


class MockObject:
    def __init__(self, name, obj_type="MESH", location=(0.0, 0.0, 0.0), has_uv=True):
        self.name = name
        self.type = obj_type
        self._location = _Vec3([float(location[0]), float(location[1]), float(location[2])])
        self.rotation_euler = [0.0, 0.0, 0.0]
        self.scale = [1.0, 1.0, 1.0]
        self.dimensions = SimpleNamespace(x=2.0, y=2.0, z=2.0)
        self.data = MockMeshData(has_uv=has_uv) if obj_type == "MESH" else SimpleNamespace()
        self.modifiers = MockModifiers()
        self.constraints = MockConstraints()
        self._selected = False
        self._visible = True

    @property
    def location(self):
        return self._location

    @location.setter
    def location(self, val):
        self._location = _Vec3([float(val[0]), float(val[1]), float(val[2])])

    def select_set(self, val):
        self._selected = bool(val)

    def select_get(self):
        return self._selected

    def visible_get(self):
        return self._visible

    def as_pointer(self):
        return id(self)


class MockObjectWithIterLoc(MockObject):
    pass


class _Vec3(list):
    @property
    def x(self):
        return self[0]

    @x.setter
    def x(self, v):
        self[0] = v

    @property
    def y(self):
        return self[1]

    @y.setter
    def y(self, v):
        self[1] = v

    @property
    def z(self):
        return self[2]

    @z.setter
    def z(self, v):
        self[2] = v


class MockModifiers(list):
    def new(self, name, type):
        mod = SimpleNamespace(name=name, type=type, ratio=1.0, use_symmetry=False, decimate_type="COLLAPSE")
        self.append(mod)
        return mod


class MockConstraints(list):
    def new(self, type):
        c = SimpleNamespace(type=type, target=None, track_axis="", up_axis="")
        self.append(c)
        return c


class MockObjects(MockCollection):
    def new(self, name, data):
        obj = MockObjectWithIterLoc(name, obj_type="CAMERA")
        obj.data = data
        return obj


class MockImages(MockCollection):
    def new(self, name, width=256, height=256, alpha=False, float_buffer=False):
        img = SimpleNamespace(
            name=name,
            width=width,
            height=height,
            colorspace_settings=SimpleNamespace(name="sRGB"),
            filepath_raw="",
            file_format="PNG",
        )

        def save():
            if img.filepath_raw:
                os.makedirs(os.path.dirname(img.filepath_raw), exist_ok=True)
                with open(img.filepath_raw, "wb") as f:
                    f.write(b"\x89PNG\r\n\x1a\nmock")

        img.save = save
        self.append(img)
        return img

    def load(self, filepath):
        return SimpleNamespace(name=os.path.basename(filepath), filepath=filepath)


class MockCameras(MockCollection):
    def new(self, name):
        cam = SimpleNamespace(name=name)
        self.append(cam)
        return cam


def install_mock_bpy(bsdf_variant="4.x"):
    bpy_mod = types.ModuleType("bpy")

    objects = MockObjects()
    cam = MockObjectWithIterLoc("Camera", obj_type="CAMERA", location=(7, -6, 5))
    light = MockObjectWithIterLoc("Light", obj_type="LIGHT", location=(4, 1, 5))
    cube = MockObjectWithIterLoc("Cube", obj_type="MESH", location=(0, 0, 0))
    objects.extend([cam, light, cube])

    materials = MockMaterials(bsdf_variant=bsdf_variant)
    cameras = MockCameras()
    images = MockImages()

    data = SimpleNamespace(
        objects=objects,
        materials=materials,
        cameras=cameras,
        images=images,
        filepath="",
    )

    eng_enum = [SimpleNamespace(identifier="BLENDER_EEVEE_NEXT"), SimpleNamespace(identifier="CYCLES")]
    scene = SimpleNamespace(
        name="Scene",
        camera=cam,
        objects=objects,
        render=SimpleNamespace(
            engine="BLENDER_EEVEE_NEXT",
            resolution_x=1920,
            resolution_y=1080,
            resolution_percentage=100,
            filepath="/tmp/default.png",
            film_transparent=False,
            image_settings=SimpleNamespace(file_format="PNG"),
            bl_rna=SimpleNamespace(properties={"engine": SimpleNamespace(enum_items=eng_enum)}),
            bake=SimpleNamespace(
                margin=16,
                use_clear=False,
                use_selected_to_active=False,
                cage_extrusion=0.0,
                use_pass_direct=True,
                use_pass_indirect=True,
                use_pass_color=True,
            ),
        ),
        cycles=SimpleNamespace(samples=128, bake_type="COMBINED"),
        eevee=SimpleNamespace(taa_render_samples=64),
    )

    view_layer = SimpleNamespace(objects=SimpleNamespace(active=cube))
    collection = SimpleNamespace(
        objects=SimpleNamespace(
            link=lambda obj: objects.append(obj) if obj not in objects else None
        )
    )
    context = SimpleNamespace(
        scene=scene,
        view_layer=view_layer,
        collection=collection,
        active_object=cube,
        mode="OBJECT",
        preferences=SimpleNamespace(addons={}),
    )

    # Track active_object dynamically
    def set_active(obj):
        context.active_object = obj
        view_layer.objects.active = obj

    def add_mesh(name, location=(0, 0, 0), verts=8, faces=6):
        idx = 1
        candidate = name
        while objects.get(candidate) is not None:
            candidate = f"{name}.{idx:03d}"
            idx += 1
        obj = MockObjectWithIterLoc(candidate, obj_type="MESH", location=location)
        obj.data = MockMeshData(verts=verts, faces=faces)
        objects.append(obj)
        set_active(obj)
        return obj

    def add_primitive(name, location=(0, 0, 0), verts=8, faces=6):
        add_mesh(name, location, verts, faces)
        return {"FINISHED"}

    def select_all(action="DESELECT"):
        for o in objects:
            o.select_set(action == "SELECT")

    def obj_delete():
        for o in list(objects):
            if o.select_get():
                objects.remove(o)

    def render_fn(write_still=True):
        if write_still and scene.render.filepath:
            os.makedirs(os.path.dirname(scene.render.filepath), exist_ok=True)
            with open(scene.render.filepath, "wb") as f:
                f.write(b"\x89PNG\r\n\x1a\nmockrender")

    def export_gltf_fn(filepath, **kwargs):
        os.makedirs(os.path.dirname(filepath), exist_ok=True)
        with open(filepath, "wb") as f:
            f.write(b"glTFmock")

    def modifier_apply(modifier):
        obj = view_layer.objects.active
        if obj and obj.type == "MESH":
            mod = next((m for m in obj.modifiers if m.name == modifier), None)
            ratio = mod.ratio if mod else 0.5
            new_faces = max(1, int(len(obj.data.polygons) * ratio))
            obj.data.polygons = obj.data.polygons[:new_faces]
            obj.data.vertices = obj.data.vertices[: max(3, int(len(obj.data.vertices) * ratio))]

    ops = SimpleNamespace(
        mesh=SimpleNamespace(
            primitive_cube_add=lambda size=1.0, location=(0, 0, 0): add_primitive("Cube", location),
            primitive_uv_sphere_add=lambda radius=0.5, segments=16, ring_count=8, location=(0, 0, 0): add_primitive("Sphere", location, 64, 48),
            primitive_cylinder_add=lambda radius=0.5, depth=1.0, vertices=32, location=(0, 0, 0): add_primitive("Cylinder", location),
            primitive_cone_add=lambda radius1=0.5, depth=1.0, vertices=32, location=(0, 0, 0): add_primitive("Cone", location),
            primitive_plane_add=lambda size=1.0, location=(0, 0, 0): add_primitive("Plane", location, 4, 1),
            primitive_torus_add=lambda major_radius=1.0, minor_radius=0.25, location=(0, 0, 0): add_primitive("Torus", location),
            primitive_monkey_add=lambda size=1.0, location=(0, 0, 0): add_primitive("Suzanne", location),
            primitive_circle_add=lambda radius=0.5, vertices=32, location=(0, 0, 0): add_primitive("Circle", location),
            primitive_grid_add=lambda size=1.0, x_subdivisions=10, y_subdivisions=10, location=(0, 0, 0): add_primitive("Grid", location),
            select_all=lambda action="SELECT": None,
        ),
        object=SimpleNamespace(
            select_all=select_all,
            delete=obj_delete,
            join=lambda: None,
            transform_apply=lambda scale=True: None,
            mode_set=lambda mode="OBJECT": setattr(context, "mode", mode),
            shade_smooth=lambda: None,
            duplicate=lambda: add_mesh(f"{view_layer.objects.active.name}_copy"),
            modifier_apply=modifier_apply,
            bake=lambda type="COMBINED": None,
        ),
        transform=SimpleNamespace(vertex_random=lambda offset=0.1, seed=0: None),
        uv=SimpleNamespace(
            smart_project=lambda: None,
            cube_project=lambda: None,
            sphere_project=lambda: None,
            cylinder_project=lambda: None,
        ),
        render=SimpleNamespace(render=render_fn),
        export_scene=SimpleNamespace(
            gltf=export_gltf_fn,
            fbx=export_gltf_fn,
        ),
        wm=SimpleNamespace(
            obj_export=export_gltf_fn,
            save_as_mainfile=lambda filepath, copy=False: setattr(data, "filepath", filepath) if not copy else None,
            read_factory_settings=lambda use_empty=False: objects.clear(),
            open_mainfile=lambda filepath: setattr(data, "filepath", filepath),
        ),
    )

    registered_timers = set()
    timers = SimpleNamespace(
        register=lambda fn: registered_timers.add(fn),
        unregister=lambda fn: registered_timers.discard(fn),
        is_registered=lambda fn: fn in registered_timers,
        _set=registered_timers,
    )

    app = SimpleNamespace(version_string="5.3.0 (Mock)", timers=timers)

    bpy_mod.data = data
    bpy_mod.context = context
    bpy_mod.ops = ops
    bpy_mod.app = app

    # No `bpy.types` attribute so addon skips Blender UI class registration cleanly in headless tests
    sys.modules["bpy"] = bpy_mod
    return bpy_mod
