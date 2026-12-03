/**
 * Blender MCP Server - Bake Textures Tool
 * Uses async task execution to handle long bakes without timing out.
 */

import { z } from 'zod';
import { log } from '../utils/logger.js';
import { sessionManager } from '../sessions/manager.js';
import { taskManagerService } from '../tasks/manager.js';

export const bakeTexturesSchema = {
    object_name: z.string().describe('Object'),
    bake_types: z.array(z.enum([
        'COMBINED', 'DIFFUSE', 'NORMAL', 'AO', 'ROUGHNESS', 'METALLIC', 'EMIT', 'SHADOW',
    ])).default(['DIFFUSE', 'NORMAL', 'AO']).describe('Bake types'),
    output_dir: z.string().describe('Output dir'),
    resolution: z.number().int().min(128).max(8192).default(1024).describe('Res'),
    samples: z.number().int().min(1).max(512).default(64).describe('Samples'),
    margin: z.number().int().min(0).max(64).default(4).describe('Margin px'),
    highpoly_source: z.string().optional().describe('Highpoly obj'),
    cage_extrusion: z.number().min(0).max(1).default(0.1).describe('Cage dist'),
    async: z.boolean().default(false).describe('Return task_id immediately without waiting'),
};

export type BakeTexturesParams = {
    object_name: string;
    bake_types: Array<'COMBINED' | 'DIFFUSE' | 'NORMAL' | 'AO' | 'ROUGHNESS' | 'METALLIC' | 'EMIT' | 'SHADOW'>;
    output_dir: string;
    resolution: number;
    samples: number;
    margin: number;
    highpoly_source?: string;
    cage_extrusion: number;
    async?: boolean;
};

interface BakeResponseData {
    object_name?: string;
    n?: string;
    baked_maps?: string[];
    maps?: string[];
    output_dir?: string;
    resolution?: number;
    res?: number;
    total_time_seconds?: number;
    t?: number;
}

export async function handleBakeTextures(params: BakeTexturesParams): Promise<{
    content: Array<{ type: 'text'; text: string }>;
}> {
    log.debug('bake', params);
    const bridge = sessionManager.getBridge();
    const payload = {
        object_name: params.object_name,
        bake_types: params.bake_types,
        output_dir: params.output_dir,
        resolution: params.resolution,
        samples: params.samples,
        margin: params.margin,
        highpoly_source: params.highpoly_source,
        cage_extrusion: params.cage_extrusion,
    };

    if (params.async) {
        const submitted = await taskManagerService.submit(bridge, 'bake_textures', payload);
        return {
            content: [{
                type: 'text',
                text: JSON.stringify(
                    submitted.success
                        ? { ok: 1, async: true, task: submitted.data }
                        : { ok: 0, e: submitted.error },
                ),
            }],
        };
    }

    const response = await bridge.executeLongRunning('bake_textures', payload);

    if (response.success && response.data) {
        const d = response.data as BakeResponseData;
        return {
            content: [{
                type: 'text',
                text: JSON.stringify({
                    ok: 1,
                    n: d.object_name ?? d.n ?? params.object_name,
                    maps: d.baked_maps ?? d.maps,
                    res: d.resolution ?? d.res ?? params.resolution,
                    t: d.total_time_seconds ?? d.t,
                }),
            }],
        };
    }

    return {
        content: [{
            type: 'text',
            text: JSON.stringify({ ok: 0, e: response.error }),
        }],
    };
}
