#====================== BEGIN GPL LICENSE BLOCK ======================
#
#  This program is free software; you can redistribute it and/or
#  modify it under the terms of the GNU General Public License
#  as published by the Free Software Foundation; either version 2
#  of the License, or (at your option) any later version.
#
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
#  GNU General Public License for more details.
#
#  You should have received a copy of the GNU General Public License
#  along with this program; if not, write to the Free Software Foundation,
#  Inc., 51 Franklin Street, Fifth Floor, Boston, MA 02110-1301, USA.
#
#======================= END GPL LICENSE BLOCK ========================

# <pep8 compliant>

import bpy
import re
import time
import traceback
import sys
from .utils import (
    rig_module_name, get_rig_type, create_widget, assign_all_widgets,
    is_org, is_mch, is_jig, random_id, basename,
    copy_attributes, gamma_correct, get_rig_name, copy_bone,
    MetarigError
)
from . import rig_lists
from mathutils import Vector


RIG_MODULE = "rigs"


class Timer:
    def __init__(self):
        self.timez = time.time()

    def tick(self, string):
        t = time.time()
        print(string + "%.3f" % (t - self.timez))
        self.timez = t


def set_library_overridable(owner, prop):
    """ Mark a custom property copied from the metarig as library overridable,
        so it can be animated when the generated rig is linked via Library Override.
        (Properties created by rig types already use rna_idprop_ui_create(..., overridable=True).)
    """
    try:
        owner.property_overridable_library_set('["%s"]' % bpy.utils.escape_identifier(prop), True)
    except (TypeError, ValueError):
        pass


def snapshot_rna_values(struct, skip=()):
    """ Returns writable non-pointer property values of a RNA struct as plain Python values.
        Unlike keeping the struct itself, the result stays valid after the struct is freed.
    """
    values = {}
    for prop in struct.bl_rna.properties:
        key = prop.identifier
        if key in skip or key == 'rna_type' or prop.is_readonly or prop.type in {'POINTER', 'COLLECTION'}:
            continue
        value = getattr(struct, key)
        if prop.type != 'STRING' and getattr(prop, 'is_array', False):
            value = tuple(value)
        values[key] = value
    return values


def restore_rna_values(struct, values):
    for key, value in values.items():
        try:
            setattr(struct, key, value)
        except (AttributeError, TypeError, ValueError):
            pass


def find_action_slot(action, identifier):
    if action and identifier:
        return next((s for s in action.slots if s.identifier == identifier), None)
    return None


ANIMDATA_SKIP_PROPS = {'action', 'action_slot', 'action_slot_handle', 'last_slot_identifier', 'use_tweak_mode'}
NLA_STRIP_SKIP_PROPS = {'action', 'action_slot', 'action_slot_handle', 'last_slot_identifier'}


def save_animation_data(obj):
    """ Saves action, slot and NLA tracks of the object as plain values (see snapshot_rna_values). """
    ad = obj.animation_data
    if ad is None:
        return None
    tracks = []
    for track in ad.nla_tracks:
        strips = []
        for strip in track.strips:
            if strip.type != 'CLIP' or strip.action is None:
                print("GameRig: Warning. NLA strip '%s' (%s) is not restored." % (strip.name, strip.type))
                continue
            strips.append({
                'action' : strip.action,
                'slot'   : strip.action_slot.identifier if strip.action_slot else '',
                'values' : snapshot_rna_values(strip, NLA_STRIP_SKIP_PROPS),
            })
        tracks.append({'values' : snapshot_rna_values(track), 'strips' : strips})
    return {
        'action' : ad.action,
        'slot'   : ad.action_slot.identifier if ad.action_slot else '',
        'values' : snapshot_rna_values(ad, ANIMDATA_SKIP_PROPS),
        'tracks' : tracks,
    }


def restore_animation_data(obj, saved):
    if saved is None:
        return
    ad = obj.animation_data or obj.animation_data_create()
    restore_rna_values(ad, saved['values'])

    for track_info in saved['tracks']:
        try:
            track = ad.nla_tracks.new()
            for strip_info in track_info['strips']:
                values = strip_info['values']
                strip = track.strips.new(values.get('name', ''), int(values.get('frame_start', 0)), strip_info['action'])
                slot = find_action_slot(strip_info['action'], strip_info['slot'])
                if slot:
                    strip.action_slot = slot
                restore_rna_values(strip, values)
                # re-apply the frame range, as other properties (scale, repeat, ...) may have moved it
                restore_rna_values(strip, {k : values[k] for k in ('frame_start', 'frame_end') if k in values})
            restore_rna_values(track, track_info['values'])
        except Exception:
            print("GameRig: Warning. failed to restore NLA track '%s'." % track_info['values'].get('name', ''))
            traceback.print_exc()

    if saved['action']:
        ad.action = saved['action']
        slot = find_action_slot(saved['action'], saved['slot'])
        if slot:
            ad.action_slot = slot


def get_rig_org_bones(rig):
    """ Returns names of the original bones controlled by the rig.
    """
    # face rig: org_bones holds abstract names, actual bone names are the values of abs_name_map
    abs_name_map = getattr(rig, 'abs_name_map', None)
    if abs_name_map:
        return list(abs_name_map.values())
    org_bones = getattr(rig, 'org_bones', None)
    if org_bones:
        return list(org_bones)
    org_bone = getattr(rig, 'org_bone', None)
    return [org_bone] if org_bone else []


def get_generation_target(context, metarig, rig_name):
    return next((obj for obj in context.collection.objects
                 if obj != metarig and obj.type == 'ARMATURE' and obj.name == rig_name), None)


def generate_rig(context, metarig):
    """Generate a rig synchronously and return any generation error."""
    steps = generate_rig_steps(context, metarig)
    while True:
        try:
            next(steps)
        except StopIteration as result:
            return result.value


def generate_rig_steps(context, metarig):
    """Yield progress between generation steps and return any generation error."""
    t = Timer()

    # clear created widget list
    if hasattr(create_widget, 'created_widgets'):
        del create_widget.created_widgets
    # clear copied bone list
    if hasattr(copy_bone, 'copied'):
        del copy_bone.copied

    # Find overwrite target rig if exists
    rig_name = get_rig_name(metarig)

    print("Fetch rig (%s)." % rig_name)
    obj = get_generation_target(context, metarig, rig_name)
    if obj and not obj in context.visible_objects:
        return "GAMERIG ERROR: Overwritee rig '%s' is hidden. Cannot Operate." % obj.name

    if not metarig.data.gamerig.rig_name:
        metarig.data.gamerig.rig_name = rig_name

    # Random string with time appended so that
    # different rigs don't collide id's
    rig_id = (obj.data.get("gamerig_id") if obj else None) or random_id()

    # Initial configuration
    rest_backup = metarig.data.pose_position
    metarig.data.pose_position = 'REST'

    bpy.ops.object.mode_set(mode='OBJECT')

    view_layer = context.view_layer
    collection = context.collection
    layer_collection = context.layer_collection
    #------------------------------------------
    # Create/find the rig object and set it up

    # Check if the generated rig already exists, so we can
    # regenerate in the same object.  If not, create a new
    # object to generate the rig in.
    
    previous_animation_data = None
    toggledArmatureModifiers = []
    if obj:
        print("Overwrite existing rig.")
        try:
            # toggle armature object to metarig if it using generated rig.
            # (referensing rig overwriting makes script runs very slowly)
            for i in collection.objects:
                for j in i.modifiers:
                    if j.type == 'ARMATURE' and j.object == obj:
                        toggledArmatureModifiers.append(j)
                        j.object = metarig
            # Get rid of anim data in case the rig already existed
            print("Clear rig animation data.")
            # NOTE: animation_data_clear() frees the NLA tracks/strips, so save them as plain values beforehand.
            previous_animation_data = save_animation_data(obj)
            obj.animation_data_clear()
            obj.data.animation_data_clear()
        except KeyError:
            print("Overwrite failed.")
            obj = None
    
    if obj is None:
        print("Create new rig.")
        name = metarig.data.gamerig.rig_name or "rig"
        obj = bpy.data.objects.new(name, bpy.data.armatures.new(name))  # in case name 'rig' exists it will be rig.001
        obj.display_type = 'WIRE'
        collection.objects.link(obj)
        # Put the rig_name in the armature custom properties
        obj.data["gamerig_id"] = rig_id
        obj.location            = metarig.location
        obj.rotation_mode       = metarig.rotation_mode
        obj.rotation_euler      = metarig.rotation_euler
        obj.rotation_quaternion = metarig.rotation_quaternion
        obj.rotation_axis_angle = metarig.rotation_axis_angle
        obj.scale               = metarig.scale

    # apply rotation for metarig / rig
    bpy.ops.object.select_all(action='DESELECT')
    metarig_rotation_euler_backup      = metarig.rotation_euler.copy()
    metarig_rotation_quaternion_backup = metarig.rotation_quaternion.copy()
    metarig_rotation_axis_angle_backup = Vector(metarig.rotation_axis_angle)
    rig_rotation_euler_backup      = obj.rotation_euler.copy()
    rig_rotation_quaternion_backup = obj.rotation_quaternion.copy()
    rig_rotation_axis_angle_backup = Vector(obj.rotation_axis_angle)
    metarig_needs_apply_rot = abs(metarig_rotation_axis_angle_backup.angle) > 0 if metarig.rotation_mode == 'AXIS_ANGLE' else \
        abs(metarig_rotation_quaternion_backup.angle) > 0 if metarig.rotation_mode == 'QUATERNION' else \
        abs(metarig_rotation_euler_backup.x) > 0 or abs(metarig_rotation_euler_backup.y) > 0 or abs(metarig_rotation_euler_backup.z) > 0
    obj_needs_apply_rot = abs(rig_rotation_axis_angle_backup.angle) > 0 if obj.rotation_mode == 'AXIS_ANGLE' else \
        abs(rig_rotation_quaternion_backup.angle) > 0 if obj.rotation_mode == 'QUATERNION' else \
        abs(rig_rotation_euler_backup.x) > 0 or abs(rig_rotation_euler_backup.y) > 0 or abs(rig_rotation_euler_backup.z) > 0
    metarig.select_set(metarig_needs_apply_rot)
    obj.select_set(obj_needs_apply_rot)
    if metarig_needs_apply_rot or obj_needs_apply_rot:
        bpy.ops.object.transform_apply(location=False, rotation=True, scale=False)

    obj.data.pose_position = 'POSE'

    # Select generated rig object
    metarig.select_set(False)
    obj.select_set(True)
    view_layer.objects.active = obj

    # Get parented objects to restore later
    childs = {}  # {object: bone}
    for child in obj.children:
        childs[child] = child.parent_bone

    # Remove all bones from the generated rig armature.
    bpy.ops.object.mode_set(mode='EDIT')
    for bone in obj.data.edit_bones:
        obj.data.edit_bones.remove(bone)
    bpy.ops.object.mode_set(mode='OBJECT')

    # Remove all bone collections.
    for col in list(obj.data.collections):
        obj.data.collections.remove(col)
    bpy.ops.object.mode_set(mode='OBJECT')

    # Create temporary duplicates for merging
    temp_rig_1 = metarig.copy()
    temp_rig_1.data = metarig.data.copy()
    collection.objects.link(temp_rig_1)

    temp_rig_2 = metarig.copy()
    temp_rig_2.data = obj.data
    collection.objects.link(temp_rig_2)

    # Select the temp rigs for merging
    for objt in collection.objects:
        objt.select_set(False)  # deselect all objects
    temp_rig_1.select_set(True)
    temp_rig_2.select_set(True)
    view_layer.objects.active = temp_rig_2

    # Merge the temporary rigs
    bpy.ops.object.join()

    # Delete the second temp rig
    bpy.ops.object.delete()

    # Select the generated rig
    for objt in view_layer.objects:
        objt.select_set(False)  # deselect all objects
    obj.select_set(True)
    view_layer.objects.active = obj

    # Copy metarig's Custom properties to rig
    for prop in metarig.data.keys():
        try:
            if prop != "_RNA_UI" and prop != "gamerig" and prop != "gamerig_id":
                obj.data[prop] = metarig.data[prop]
                set_library_overridable(obj.data, prop)
                try:
                    org_ui = metarig.data.id_properties_ui(prop)
                    obj.data.id_properties_ui(prop).update_from(org_ui)
                except TypeError:
                    pass
        except KeyError:
            pass

    # Copy over bone properties
    for bone in metarig.data.bones:
        bone_gen = obj.data.bones[bone.name]

        # B-bone stuff
        bone_gen.bbone_segments = bone.bbone_segments
        bone_gen.bbone_easein = bone.bbone_easein
        bone_gen.bbone_easeout = bone.bbone_easeout

    # Copy over the pose_bone properties
    for bone in metarig.pose.bones:
        bone_gen = obj.pose.bones[bone.name]

        # Rotation mode and transform locks
        bone_gen.rotation_mode = bone.rotation_mode
        bone_gen.lock_rotation = tuple(bone.lock_rotation)
        bone_gen.lock_rotation_w = bone.lock_rotation_w
        bone_gen.lock_rotations_4d = bone.lock_rotations_4d
        bone_gen.lock_location = tuple(bone.lock_location)
        bone_gen.lock_scale = tuple(bone.lock_scale)

        # Custom properties
        for prop in bone.keys():
            try:
                bone_gen[prop] = bone[prop]
                set_library_overridable(bone_gen, prop)
                try:
                    org_ui = bone.id_properties_ui(prop)
                    bone_gen.id_properties_ui(prop).update_from(org_ui)
                except TypeError:
                    pass
            except KeyError:
                pass

    # Clear drivers
    if obj.animation_data:
        for d in obj.animation_data.drivers:
            try:
                obj.driver_remove(d.data_path)
            except TypeError:
                pass
    
    t.tick("Duplicate rig: ")
    #----------------------------------
    # Make a list of the original bones so we can keep track of them.
    original_bones = [bone.name for bone in obj.data.bones]

    # Create a sorted list of the original bones, sorted in the order we're
    # going to traverse them for rigging.
    # (root-most -> leaf-most, alphabetical)
    bones_sorted = []
    for name in original_bones:
        bones_sorted.append(name)
    bones_sorted.sort()  # first sort by names
    bones_sorted.sort(key=lambda bone: len(obj.pose.bones[bone].parent_recursive))  # then parents before children
    t.tick("Make list of org bones: ")

    #----------------------------------
    error = None
    def append_error(bone, rig, e):
        nonlocal error
        errorstr  = "failed at rig '%s' (%s)." % (bone, rig.__class__.__module__) if rig else "failed at rig '%s'." % bone
        errorstr += "\n   " + e.message
        print("GameRig: %s" % errorstr)
        if error:
            error += '\n' + errorstr
        else:
            error = errorstr
    
    # Original bones controlled by any rig. The others keep their metarig bone collections.
    rigged_bones = set()

    try:
        # Collect/initialize all the rigs.
        rigs = {}
        rigtypes = set()
        bpy.ops.object.mode_set(mode='EDIT')
        for bone in bones_sorted:
            try:
                rig = get_bone_rig(metarig, obj, bone, rigtypes)
                if rig:
                    rigs[bone] = rig
                    rigged_bones.add(bone)
                    rigged_bones.update(get_rig_org_bones(rig))
            except MetarigError as e:
                append_error(bone, None, e)
        t.tick("Initialize rigs: ")

        # Count the work in the two rig loops, plus preparation, copying and finishing.
        total_steps = 2 * len(rigs) + 3
        completed = 1
        yield completed / total_steps

        # Generate all the rigs.
        bpy.ops.object.mode_set(mode='OBJECT')
        context.view_layer.objects.active = obj
        obj.select_set(True)
        tt = Timer()
        ui_scripts = []

        # Go into editmode in the rig armature
        bpy.ops.object.mode_set(mode='EDIT')
        for bone, rig in dict(rigs.items()).items():
            try:
                script = rig.generate(context)
                if script and len(script) > 0:
                    ui_scripts.append(script)
            except MetarigError as e:
                append_error(bone, rig, e)
                del rigs[bone]
            tt.tick("Generate rig : %s (%s): " % (bone, rig.__class__.__module__))
            completed += 1
            yield completed / total_steps

        # Go into objectmode in the rig armature
        bpy.ops.object.mode_set(mode='OBJECT')

        # Copy Constraints
        for bone in metarig.pose.bones:
            bone_gen = obj.pose.bones[bone.name]
            
            for con1 in bone.constraints:
                con2 = bone_gen.constraints.new(type=con1.type)
                copy_attributes(con1, con2)

                # Set metarig target to rig target
                if "target" in dir(con2):
                    if con2.target == metarig:
                        con2.target = obj

        # Copy drivers
        if metarig.animation_data:
            for d1 in metarig.animation_data.drivers:
                d2 = obj.driver_add(d1.data_path)
                copy_attributes(d1, d2)
                copy_attributes(d1.driver, d2.driver)

                # Remove default modifiers, variables, etc.
                for m in d2.modifiers:
                    d2.modifiers.remove(m)
                for v in d2.driver.variables:
                    d2.driver.variables.remove(v)

                # Copy modifiers
                for m1 in d1.modifiers:
                    m2 = d2.modifiers.new(type=m1.type)
                    copy_attributes(m1, m2)

                # Copy variables
                for v1 in d1.driver.variables:
                    v2 = d2.driver.variables.new()
                    copy_attributes(v1, v2)
                    for i in range(len(v1.targets)):
                        copy_attributes(v1.targets[i], v2.targets[i])
                        # Switch metarig targets to rig targets
                        if v2.targets[i].id == metarig:
                            v2.targets[i].id = obj

                        # Mark targets that may need to be altered after rig generation
                        target = v2.targets[i]
                        # If a custom property
                        if v2.type == 'SINGLE_PROP' and re.match('^pose.bones\["[^"\]]*"\]\["[^"\]]*"\]$', target.data_path):
                            target.data_path = "GAMERIG-" + target.data_path

                # Copy key frames
                try:
                    for i in range(len(d1.keyframe_points)):
                        d2.keyframe_points.add()
                        k1 = d1.keyframe_points[i]
                        k2 = d2.keyframe_points[i]
                        copy_attributes(k1, k2)
                except TypeError:
                    pass
        
        completed += 1
        yield completed / total_steps

        for bone, rig in rigs.items():
            try:
                rig.postprocess(context)
            except MetarigError as e:
                append_error(bone, rig, e)
            tt.tick("PostProcess rig : %s (%s): " % (bone, rig.__class__.__module__))
            completed += 1
            yield completed / total_steps
        t.tick("Generate rigs: ")
    except Exception as e:
        # Cleanup if something goes wrong
        print("GameRig: failed to generate rig.")
        metarig.data.pose_position = rest_backup
        obj.data.pose_position = 'POSE'
        bpy.ops.object.mode_set(mode='OBJECT')

        # Continue the exception
        raise e

    yield (total_steps - 1) / total_steps

    # Alter marked driver targets
    if obj.animation_data:
        for d in obj.animation_data.drivers:
            for v in d.driver.variables:
                for target in v.targets:
                    if target.data_path.startswith("GAMERIG-"):
                        temp, bone, prop = tuple([x.strip('"]') for x in target.data_path.split('["')])
                        if bone in obj.data.bones and prop in obj.pose.bones[bone].keys():
                            target.data_path = target.data_path[8:]
                        else:
                            target.data_path = 'pose.bones["%s"]["%s"]' % (basename(bone), prop) #?

    # Get a list of all the bones in the armature
    bones = [bone.name for bone in obj.data.bones]
    metabones = [bone.name for bone in metarig.data.bones]

    # All the others make non-deforming.
    for bone in bones:
        if not (is_org(bone) or bone in metabones):
            b = obj.data.bones[bone]
            b.use_deform = False

    # Reveal all the BoneCollection with control bones on them
    for col in obj.data.collections:
        col.is_visible = True

    # Unassign all the bones with names starting with "MCH-" or rigged original bones from any collection.
    # Original bones not controlled by any rig keep their metarig bone collections (and are also assigned to ORG below).
    for bone in bones:
        if is_mch(obj.data.bones[bone].name) or (bone in original_bones and bone in rigged_bones):
            for col in obj.data.collections:
                col.unassign(obj.data.bones[bone])

    # Assign all the bones with names starting with "MCH-" to their bone collection.
    obj.data.collections.new('MCH')
    obj.data.collections[-1].is_visible = False
    for bone in bones:
        if is_mch(obj.data.bones[bone].name):
            obj.data.collections[-1].assign(obj.data.bones[bone])

    # Assign all the original bones to their bone collection.
    obj.data.collections.new('ORG')
    obj.data.collections[-1].is_visible = False
    for bone in original_bones:
        obj.data.collections[-1].assign(obj.data.bones[bone])

    # Assign shapes to bones
    assign_all_widgets(obj)

    # Generate the UI script
    rig_ui_name = 'gamerig_ui_%s.py' % rig_id

    if rig_ui_name in bpy.data.texts.keys():
        script = bpy.data.texts[rig_ui_name]
        try:
            script.as_module().unregister()
        except:
            pass
        script.clear()
    else:
        script = bpy.data.texts.new(rig_ui_name)

    operator_scripts = ''
    for rigt in rigtypes:
        try:
            rigt.operator_script
        except AttributeError:
            pass
        else:
            operator_scripts += rigt.operator_script(rig_id)

    uitemplate = rig_lists.riguitemplate_dic[metarig.data.gamerig.rig_ui_template]

    script.write(
        uitemplate[0].format(
            rig_id=rig_id,
            operators=operator_scripts,
            properties=properties_ui(ui_scripts),
            bone_collections=bone_collections_ui(metarig.data.collections)
        )
    )
    script.use_module = True

    print("GameRig: try to register ui script.")
    # Register UI script
    try:
        script.as_module().register()
    except AttributeError:
        pass
    
    t.tick("register ui script done: ")

    # Set up bone colors
    setup_bone_colors(obj, metarig)

    # Remove all jig bones.
    bpy.ops.object.mode_set(mode='EDIT')
    for bone in [bone.name for bone in obj.data.edit_bones]:
        if is_jig(bone):
            obj.data.edit_bones.remove(obj.data.edit_bones[bone])

    #----------------------------------
    # Deconfigure
    bpy.ops.object.mode_set(mode='OBJECT')

    # Restore original rotation

    if metarig_needs_apply_rot or obj_needs_apply_rot:

        metarig_rotation_euler_inverted = metarig_rotation_euler_backup.copy()
        metarig_rotation_euler_inverted.x *= -1
        metarig_rotation_euler_inverted.y *= -1
        metarig_rotation_euler_inverted.z *= -1

        metarig_rotation_axis_angle_inverted = metarig_rotation_axis_angle_backup.copy()
        metarig_rotation_axis_angle_inverted.w *= -1

        metarig.rotation_euler      = metarig_rotation_euler_inverted
        metarig.rotation_quaternion = metarig_rotation_quaternion_backup.inverted()
        metarig.rotation_axis_angle = metarig_rotation_axis_angle_inverted

        rig_rotation_euler_inverted = rig_rotation_euler_backup.copy()
        rig_rotation_euler_inverted.x *= -1
        rig_rotation_euler_inverted.y *= -1
        rig_rotation_euler_inverted.z *= -1

        rig_rotation_axis_angle_inverted = rig_rotation_axis_angle_backup.copy()
        rig_rotation_axis_angle_inverted.w *= -1

        obj.rotation_euler      = rig_rotation_euler_inverted
        obj.rotation_quaternion = rig_rotation_quaternion_backup.inverted()
        obj.rotation_axis_angle = rig_rotation_axis_angle_inverted

        bpy.ops.object.select_all(action='DESELECT')
        metarig.select_set(metarig_needs_apply_rot)
        obj.select_set(obj_needs_apply_rot)
        bpy.ops.object.transform_apply(location=False, rotation=True, scale=False)

    for ob in bpy.data.objects:
        if ob.parent == obj:
            for i in range(len(ob.rotation_euler)):
                if abs(ob.rotation_euler[i]) <= sys.float_info.epsilon:
                    ob.rotation_euler[i] = 0
            for i in range(len(ob.rotation_quaternion)):
                if abs(ob.rotation_quaternion[i]) <= sys.float_info.epsilon:
                    ob.rotation_quaternion[i] = 0
            for i in range(len(ob.rotation_axis_angle)):
                if abs(ob.rotation_axis_angle[i]) <= sys.float_info.epsilon:
                    ob.rotation_axis_angle[i] = 0

    metarig.rotation_euler      = metarig_rotation_euler_backup
    metarig.rotation_quaternion = metarig_rotation_quaternion_backup
    metarig.rotation_axis_angle = metarig_rotation_axis_angle_backup

    obj.rotation_euler      = rig_rotation_euler_backup
    obj.rotation_quaternion = rig_rotation_quaternion_backup
    obj.rotation_axis_angle = rig_rotation_axis_angle_backup
    
    metarig.select_set(False)
    obj.select_set(True)

    metarig.data.pose_position = rest_backup
    
    obj.data.pose_position = 'POSE'

    # Restore toggled armature modifiers
    for i in toggledArmatureModifiers:
        i.object = obj
    # Restore parent to bones
    for child, sub_parent in childs.items():
        if sub_parent in obj.pose.bones:
            mat = child.matrix_world.copy()
            child.parent_bone = sub_parent
            child.matrix_world = mat
    # Restore active collection
    view_layer.active_layer_collection = layer_collection

    # Restore action and NLA tracks
    restore_animation_data(obj, previous_animation_data)

    t.tick("The rest: ")
    return error


def setup_bone_colors(obj, metarig):

    bpy.ops.object.mode_set(mode='OBJECT')
    pbs = obj.pose.bones
    collections = metarig.data.collections
    groups = metarig.data.gamerig.colors

    for pb in pbs:
        g_id = -1
        for c in pb.bone.collections:
            if c.name in collections and collections[c.name].gamerig.group > 0:
                g_id = collections[c.name].gamerig.group - 1
                break
        if g_id >= 0:
            pb.color.palette = 'CUSTOM'
            pb.color.custom.normal = gamma_correct(groups[g_id].normal)
            pb.color.custom.select = gamma_correct(groups[g_id].select)
            pb.color.custom.active = gamma_correct(groups[g_id].active)


def get_bone_rig(metarig, obj, bone_name, rigtypes, halt_on_missing=False):
    """ Fetch all the rigs specified on a bone.
    """
    rig_type = metarig.pose.bones[bone_name].gamerig.name
    rig_type = rig_type.replace(" ", "")

    if rig_type == "":
        pass
    else:
        # Get the rig
        try:
            rigt = next((rigt for rigt in rigtypes if rigt.__name__ == rig_module_name(rig_type)), None)
            if not rigt:
                rigt = get_rig_type(rig_type)
            rig = rigt.Rig(obj, bone_name, metarig.pose.bones[bone_name])
        except ImportError:
            message = "Rig Type Missing: python module for type '%s' not found (bone: %s)" % (rig_type, bone_name)
            if halt_on_missing:
                raise MetarigError(message)
            else:
                print(message)
                print('print_exc():')
                traceback.print_exc(file=sys.stdout)
        except MetarigError:
            raise
        except Exception as e:
            message = "GAMERIG ERROR: Bone '%s': failed to initialize rig '%s' (%s) - %s" % (
                bone_name,
                rig_type,
                type(e).__name__,
                e,
            )
            raise MetarigError(message)
        else:
            rigtypes.add(rigt)
            return rig


def get_xy_spread(bones):
    x_max = 0
    y_max = 0
    for b in bones:
        x_max = max((x_max, abs(b.head[0]), abs(b.tail[0])))
        y_max = max((y_max, abs(b.head[1]), abs(b.tail[1])))

    return max((x_max, y_max))


def param_matches_type(param_name, rig_type):
    """ Returns True if the parameter name is consistent with the rig type.
    """
    if param_name.rsplit(".", 1)[0] == rig_type:
        return True
    else:
        return False


def param_name(param_name, rig_type):
    """ Get the actual parameter name, sans-rig-type.
    """
    return param_name[len(rig_type) + 1:]


def properties_ui(scripts):
    """ Turn a concatened string of Property UI scripts.
    """
    code = ""
    for s in scripts:
        code += "\n        " + s.replace("\n", "\n        ") + "\n"
    return code


def bone_collections_ui(collections):
    """ Turn a list of booleans + a list of names into a bone collection UI.
    """

    rows = {}
    for c in collections:
        if c.gamerig.row > 0:
            if c.gamerig.row not in rows:
                rows[c.gamerig.row] = []
            rows[c.gamerig.row].append(c.name)

    keys = list(rows.keys())
    keys.sort()

    code = ""

    for key in keys:
        code += "\n        row = col.row()\n"
        i = 0
        for n in rows[key]:
            if i > 3:
                code += "\n        row = col.row()\n"
                i = 0
            code += f"        row.prop(context.active_object.data.collections['{n}'], 'is_visible', toggle=True, text='{n}')\n"
            i += 1

    return code
