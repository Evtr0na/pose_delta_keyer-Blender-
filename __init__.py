bl_info = {
    "name": "Pose Delta Keyer (姿态增量打帧)",
    "author": "",
    "version": (0, 1, 0),
    "blender": (4, 2, 0),
    "location": "3D View > Sidebar (N) > 姿态增量",
    "description": "把当前帧选中骨骼的全局增量叠加到指定帧并插入关键帧",
    "category": "Animation",
}

"""
用法：
1. 姿态模式，选中要操作的骨骼。
2. 当前帧（源帧）手动调姿态。不要打关键帧，关闭自动关键帧。
3. 填写目标帧（如 1,5,22 或 70-92），勾选 Location/Rotation/Scale。
4. 点“应用增量并插帧”。

增量的含义：
- 自动以“源帧当前姿态 − 源帧原本动画姿态”为增量；
- Location / Rotation 在全局（世界）空间叠加；
- Scale 按每根骨骼自身轴的比例乘法叠加；
- 只改变选中的骨骼，且只给勾选的通道插帧。
"""

import re

import bpy
from mathutils import Matrix, Vector

EPS_LOC = 1.0e-6
EPS_ROT = 1.0e-4
EPS_SCALE = 1.0e-6


def parse_frames(text):
    """Parse '1,5,22' and '70-92' style frame lists. Returns sorted unique frames."""
    text = (text or "").strip()
    if not text:
        return []
    text = text.replace("，", ",").replace("；", ",").replace(";", ",")
    text = text.replace("～", "-").replace("~", "-").replace("–", "-").replace("—", "-")
    text = re.sub(r"\s*-\s*", "-", text)

    frames = set()
    for part in re.split(r"[,\s]+", text):
        if not part:
            continue
        if "-" in part:
            pieces = part.split("-")
            if len(pieces) != 2 or not all(piece.isdigit() for piece in pieces):
                raise ValueError("目标帧格式不对：%s" % part)
            start, end = (int(piece) for piece in pieces)
            if end >= start:
                frames.update(range(start, end + 1))
            else:
                frames.update(range(end, start + 1))
        elif part.isdigit():
            frames.add(int(part))
        else:
            raise ValueError("目标帧格式不对：%s" % part)
    return sorted(frames)


def selected_key_frames(action, slot_handle):
    frames = set()
    layers = getattr(action, "layers", None)

    def add_from_fcurve(fcurve):
        for point in fcurve.keyframe_points:
            if point.select_control_point:
                frames.add(int(round(point.co[0])))

    if layers:
        for layer in layers:
            for strip in layer.strips:
                for bag in strip.channelbags:
                    if slot_handle is not None and getattr(bag, "slot_handle", None) != slot_handle:
                        continue
                    for fcurve in bag.fcurves:
                        add_from_fcurve(fcurve)
    elif hasattr(action, "fcurves"):
        for fcurve in action.fcurves:
            add_from_fcurve(fcurve)
    return sorted(frames)


def get_rotation(pb):
    mode = pb.rotation_mode
    if mode == "QUATERNION":
        return pb.rotation_quaternion.copy()
    if mode == "AXIS_ANGLE":
        return tuple(pb.rotation_axis_angle)
    return pb.rotation_euler.copy()


def set_rotation(pb, value):
    mode = pb.rotation_mode
    if mode == "QUATERNION":
        pb.rotation_quaternion = value
    elif mode == "AXIS_ANGLE":
        pb.rotation_axis_angle = value
    else:
        pb.rotation_euler = value


def rotation_key_path(pb):
    mode = pb.rotation_mode
    if mode == "QUATERNION":
        return "rotation_quaternion"
    if mode == "AXIS_ANGLE":
        return "rotation_axis_angle"
    return "rotation_euler"


def capture_pose(rig):
    data = []
    for pb in rig.pose.bones:
        data.append((
            pb.name,
            pb.rotation_mode,
            pb.location.copy(),
            get_rotation(pb),
            pb.scale.copy(),
        ))
    return data


def restore_pose(rig, data):
    for name, mode, location, rotation, scale in data:
        pb = rig.pose.bones.get(name)
        if pb is None:
            continue
        pb.rotation_mode = mode
        pb.location = location
        pb.scale = scale
        set_rotation(pb, rotation)


def bone_depth(pb):
    depth = 0
    parent = pb.parent
    while parent is not None:
        depth += 1
        parent = parent.parent
    return depth


class POSE_DELTA_PG_settings(bpy.types.PropertyGroup):
    target_frames: bpy.props.StringProperty(
        name="目标帧",
        default="",
        description="例如 1,5,22 或 70-92（也支持 1-5,22）",
    )
    use_location: bpy.props.BoolProperty(name="Location", default=True)
    use_rotation: bpy.props.BoolProperty(name="Rotation", default=True)
    use_scale: bpy.props.BoolProperty(name="Scale", default=True)


class POSE_DELTA_OT_fill_selected_keys(bpy.types.Operator):
    bl_idname = "pose_delta.fill_selected_keys"
    bl_label = "填入选中关键帧"
    bl_description = "把动作编辑器里当前选中的关键帧所在帧填入目标帧"

    @classmethod
    def poll(cls, context):
        obj = context.active_object
        return bool(obj and obj.type == "ARMATURE" and obj.animation_data and obj.animation_data.action)

    def execute(self, context):
        rig = context.active_object
        ad = rig.animation_data
        action = ad.action
        slot_handle = ad.action_slot.handle if ad.action_slot else None
        frames = selected_key_frames(action, slot_handle)
        if not frames:
            self.report({"WARNING"}, "当前动作里没有选中的关键帧")
            return {"CANCELLED"}
        context.scene.pose_delta_settings.target_frames = ", ".join(str(f) for f in frames)
        return {"FINISHED"}


class POSE_DELTA_OT_apply(bpy.types.Operator):
    bl_idname = "pose_delta.apply"
    bl_label = "应用增量并插帧"
    bl_description = "把当前帧选中骨骼的全局增量，叠加到目标帧的同名骨骼并插入关键帧"
    bl_options = {"REGISTER", "UNDO"}

    @classmethod
    def poll(cls, context):
        obj = context.active_object
        return bool(obj and obj.type == "ARMATURE" and obj.mode == "POSE")

    def execute(self, context):
        scene = context.scene
        rig = context.active_object
        settings = scene.pose_delta_settings

        if scene.tool_settings.use_keyframe_insert_auto:
            self.report({"ERROR"}, "自动关键帧开着：请先关闭自动插帧，再在源帧手动改骨骼")
            return {"CANCELLED"}

        ad = rig.animation_data
        if not ad or not ad.action:
            self.report({"ERROR"}, "当前骨架没有活动 Action，请先在动作编辑器里指定一个 Action")
            return {"CANCELLED"}

        try:
            targets = parse_frames(settings.target_frames)
        except ValueError as exc:
            self.report({"ERROR"}, str(exc))
            return {"CANCELLED"}
        if not targets:
            self.report({"ERROR"}, "请填写目标帧，例如 1,5,22 或 70-92")
            return {"CANCELLED"}
        if not (settings.use_location or settings.use_rotation or settings.use_scale):
            self.report({"ERROR"}, "至少勾选 Location / Rotation / Scale 中的一个")
            return {"CANCELLED"}

        selected = [pb for pb in rig.pose.bones if pb.select]
        if not selected:
            self.report({"ERROR"}, "没有选中骨骼")
            return {"CANCELLED"}

        source = scene.frame_current
        context.view_layer.update()

        # A safety snapshot of the whole pose: frame_set() resets unkeyed manual edits.
        whole_pose = capture_pose(rig)

        edited = {}
        for pb in selected:
            edited[pb.name] = {
                "location": pb.location.copy(),
                "scale": pb.scale.copy(),
                "basis_quat": pb.matrix_basis.to_quaternion(),
                "world": (rig.matrix_world @ pb.matrix).copy(),
            }

        try:
            # Re-evaluate the source frame: this restores the original animation pose
            # for channels that are animated, so we can measure the manual delta.
            scene.frame_set(source)
            context.view_layer.update()

            deltas = {}
            processed = []
            skipped = 0
            for pb in selected:
                edited_bone = edited[pb.name]
                base_loc = pb.location.copy()
                base_scale = pb.scale.copy()
                base_quat = pb.matrix_basis.to_quaternion()
                base_world = (rig.matrix_world @ pb.matrix).copy()

                changed = False
                if settings.use_location and (edited_bone["location"] - base_loc).length > EPS_LOC:
                    changed = True
                if settings.use_scale and any(
                    abs(edited_bone["scale"][i] - base_scale[i]) > EPS_SCALE for i in range(3)
                ):
                    changed = True
                if settings.use_rotation:
                    if base_quat.rotation_difference(edited_bone["basis_quat"]).angle > EPS_ROT:
                        changed = True
                if not changed:
                    skipped += 1
                    continue

                q_base = base_world.decompose()[1]
                q_edited = edited_bone["world"].decompose()[1]
                translation_delta = edited_bone["world"].translation - base_world.translation
                rotation_delta = q_edited @ q_base.inverted()
                scale_ratio = []
                for i in range(3):
                    if abs(base_scale[i]) > 1.0e-8:
                        scale_ratio.append(edited_bone["scale"][i] / base_scale[i])
                    else:
                        scale_ratio.append(1.0)

                deltas[pb.name] = {
                    "translation": translation_delta,
                    "rotation": rotation_delta,
                    "scale": scale_ratio,
                }
                processed.append(pb)

            if not processed:
                self.report({"ERROR"}, "未检测到变化：源帧手动姿态和原动画一致，或改动的通道没被勾选")
                return {"CANCELLED"}

            processed.sort(key=bone_depth)

            # Capture all target baseline poses BEFORE inserting any keys.
            # Inserting keys at one target can otherwise change the interpolation at later targets.
            target_baselines = {}
            for frame in targets:
                scene.frame_set(frame)
                context.view_layer.update()
                target_baselines[frame] = {
                    pb.name: (rig.matrix_world @ pb.matrix).copy() for pb in processed
                }

            # Apply and key.
            for frame in targets:
                scene.frame_set(frame)
                context.view_layer.update()

                for pb in processed:
                    delta = deltas[pb.name]
                    base_matrix = target_baselines[frame][pb.name]
                    loc, rot, scale = base_matrix.decompose()

                    if settings.use_location:
                        loc = loc + delta["translation"]
                    if settings.use_rotation:
                        rot = delta["rotation"] @ rot
                    if settings.use_scale:
                        scale = Vector((
                            scale.x * delta["scale"][0],
                            scale.y * delta["scale"][1],
                            scale.z * delta["scale"][2],
                        ))

                    new_world = (
                        Matrix.Translation(loc)
                        @ rot.to_matrix().to_4x4()
                        @ Matrix.Diagonal((scale.x, scale.y, scale.z, 1.0))
                    )
                    pb.matrix = rig.matrix_world.inverted() @ new_world
                    context.view_layer.update()

                for pb in processed:
                    if settings.use_location:
                        pb.keyframe_insert(data_path="location", frame=frame, group=pb.name)
                    if settings.use_rotation:
                        pb.keyframe_insert(data_path=rotation_key_path(pb), frame=frame, group=pb.name)
                    if settings.use_scale:
                        pb.keyframe_insert(data_path="scale", frame=frame, group=pb.name)

            constrained = sum(1 for pb in processed if len(pb.constraints))
            msg = "已在 %d 帧为 %d 根骨骼叠加全局增量并插帧" % (len(targets), len(processed))
            if skipped:
                msg += "；跳过 %d 根无自身变化的骨骼" % skipped
            if constrained:
                msg += "（其中 %d 根骨骼带约束）" % constrained
            self.report({"INFO"}, msg)
            return {"FINISHED"}

        except Exception as exc:
            self.report({"ERROR"}, "应用失败：%s" % exc)
            return {"CANCELLED"}

        finally:
            scene.frame_set(source)
            restore_pose(rig, whole_pose)
            context.view_layer.update()


class POSE_DELTA_PT_panel(bpy.types.Panel):
    bl_label = "姿态增量打帧"
    bl_idname = "POSE_DELTA_PT_panel"
    bl_space_type = "VIEW_3D"
    bl_region_type = "UI"
    bl_category = "姿态增量"

    @classmethod
    def poll(cls, context):
        obj = context.active_object
        return bool(obj and obj.type == "ARMATURE" and obj.mode == "POSE")

    def draw(self, context):
        layout = self.layout
        scene = context.scene
        settings = scene.pose_delta_settings
        rig = context.active_object
        selected = [pb for pb in rig.pose.bones if pb.select]

        layout.label(text="源帧（当前播放头）：%d" % scene.frame_current)
        layout.label(text="已选骨骼：%d 根" % len(selected))
        if scene.tool_settings.use_keyframe_insert_auto:
            layout.label(text="自动关键帧已开启，请先关闭", icon="ERROR")

        layout.prop(settings, "target_frames", text="目标帧")
        layout.operator("pose_delta.fill_selected_keys", text="从选中关键帧填入")

        row = layout.row()
        row.label(text="插帧通道：")
        row = layout.row(align=True)
        row.prop(settings, "use_location", toggle=True)
        row.prop(settings, "use_rotation", toggle=True)
        row.prop(settings, "use_scale", toggle=True)

        layout.separator()
        layout.operator("pose_delta.apply", text="应用增量并插帧")

        col = layout.column(align=True)
        col.label(text="目标帧例：1,5,22 或 70-92")
        col.label(text="源帧手改后不要打帧")
        col.label(text="Location/Rotation 按全局空间")
        col.label(text="Scale 按骨骼自身轴比例")


def register():
    bpy.utils.register_class(POSE_DELTA_PG_settings)
    bpy.utils.register_class(POSE_DELTA_OT_fill_selected_keys)
    bpy.utils.register_class(POSE_DELTA_OT_apply)
    bpy.utils.register_class(POSE_DELTA_PT_panel)
    bpy.types.Scene.pose_delta_settings = bpy.props.PointerProperty(type=POSE_DELTA_PG_settings)


def unregister():
    del bpy.types.Scene.pose_delta_settings
    bpy.utils.unregister_class(POSE_DELTA_PT_panel)
    bpy.utils.unregister_class(POSE_DELTA_OT_apply)
    bpy.utils.unregister_class(POSE_DELTA_OT_fill_selected_keys)
    bpy.utils.unregister_class(POSE_DELTA_PG_settings)


if __name__ == "__main__":
    register()
