/**
 * Blender MCP Server - Preview Tool
 * Quick viewport capture for AI vision feedback
 */

import { z } from 'zod';
import { log } from '../utils/logger.js';
import { sessionManager } from '../sessions/manager.js';
import * as path from 'path';
import * as os from 'os';

export const previewSchema = {
    angle: z.enum(['FRONT', 'BACK', 'LEFT', 'RIGHT', 'TOP', 'PERSPECTIVE']).default('PERSPECTIVE').describe('Camera angle'),
    focus_object: z.string().optional().describe('Object name to focus on'),
    resolution: z.number().default(512).describe('Image resolution (square)'),
};

export type PreviewParams = {
    angle: 'FRONT' | 'BACK' | 'LEFT' | 'RIGHT' | 'TOP' | 'PERSPECTIVE';
    focus_object?: string;
    resolution: number;
};

const CAMERA_ANGLES: Record<string, { location: number[]; rotation: number[] }> = {
    'FRONT': { location: [0, -10, 1], rotation: [1.5708, 0, 0] },
    'BACK': { location: [0, 10, 1], rotation: [1.5708, 0, 3.1416] },
    'LEFT': { location: [-10, 0, 1], rotation: [1.5708, 0, -1.5708] },
    'RIGHT': { location: [10, 0, 1], rotation: [1.5708, 0, 1.5708] },
    'TOP': { location: [0, 0, 10], rotation: [0, 0, 0] },
    'PERSPECTIVE': { location: [7, -7, 5], rotation: [1.0, 0, 0.785] },
};

export async function handlePreview(params: PreviewParams): Promise<{
    content: Array<{ type: 'text'; text: string }>;
}> {
    log.debug('preview', params);

    const timestamp = Date.now();
    const outputPath = path.join(os.tmpdir(), `blender_preview_${timestamp}.png`);
    const angle = CAMERA_ANGLES[params.angle] || CAMERA_ANGLES['PERSPECTIVE'];
    const focusLiteral = params.focus_object ? JSON.stringify(params.focus_object) : 'None';
    const outputLiteral = JSON.stringify(outputPath.replace(/\\/g, '/'));
    const resInt = Math.max(64, Math.min(4096, Math.round(params.resolution)));

    const script = `
scene = bpy.context.scene
orig_cam = scene.camera
orig_rx = scene.render.resolution_x
orig_ry = scene.render.resolution_y
orig_rp = scene.render.resolution_percentage
orig_fmt = scene.render.image_settings.file_format
orig_fp = scene.render.filepath
orig_eng = scene.render.engine

cam = None
cam_data = None
try:
    cam_data = bpy.data.cameras.new(name="_preview_cam")
    cam = bpy.data.objects.new("_preview_cam", cam_data)
    bpy.context.collection.objects.link(cam)
    cam.location = (${angle.location.join(', ')})
    cam.rotation_euler = (${angle.rotation.join(', ')})
    scene.camera = cam

    focus_name = ${focusLiteral}
    focus_obj = bpy.data.objects.get(focus_name) if focus_name else None
    if focus_obj:
        constraint = cam.constraints.new('TRACK_TO')
        constraint.target = focus_obj
        constraint.track_axis = 'TRACK_NEGATIVE_Z'
        constraint.up_axis = 'UP_Y'
        dims = focus_obj.dimensions
        max_dim = max(dims.x, dims.y, dims.z)
        if max_dim > 0:
            scale_factor = (max_dim * 2 + 3) / 7
            cam.location.x *= scale_factor
            cam.location.y *= scale_factor
            cam.location.z *= scale_factor

    object_count = len([obj for obj in scene.objects if obj.type == 'MESH'])

    scene.render.resolution_x = ${resInt}
    scene.render.resolution_y = ${resInt}
    scene.render.resolution_percentage = 100
    scene.render.image_settings.file_format = 'PNG'
    scene.render.filepath = ${outputLiteral}

    eng_enum = scene.render.bl_rna.properties['engine'].enum_items
    eng_ids = {item.identifier for item in eng_enum}
    for cand in ('BLENDER_EEVEE_NEXT', 'BLENDER_EEVEE'):
        if cand in eng_ids:
            scene.render.engine = cand
            break

    bpy.ops.render.render(write_still=True)
    result = f"Preview rendered: {object_count} objects"
finally:
    scene.camera = orig_cam
    scene.render.resolution_x = orig_rx
    scene.render.resolution_y = orig_ry
    scene.render.resolution_percentage = orig_rp
    scene.render.image_settings.file_format = orig_fmt
    scene.render.filepath = orig_fp
    scene.render.engine = orig_eng
    if cam is not None:
        bpy.data.objects.remove(cam, do_unlink=True)
    if cam_data is not None:
        bpy.data.cameras.remove(cam_data)
`;

    const response = await sessionManager.getBridge().executeLongRunning('run_script', { script });

    if (response.success) {
        const d = response.data as { output?: unknown; out?: unknown } | undefined;
        return {
            content: [{
                type: 'text',
                text: JSON.stringify({
                    ok: 1,
                    angle: params.angle,
                    focus: params.focus_object || 'scene',
                    resolution: resInt,
                    path: outputPath,
                    result: d?.output ?? d?.out ?? 'Preview rendered',
                    instruction: `To VIEW this preview, use Antigravity's view_file tool with path: ${outputPath}`,
                    hint: 'After viewing, you can revise the model using sculpt, blueprint, or run tools',
                }),
            }],
        };
    }

    return {
        content: [{
            type: 'text',
            text: JSON.stringify({
                ok: 0,
                e: response.error || 'Preview failed',
            }),
        }],
    };
}
