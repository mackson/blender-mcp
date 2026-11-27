/**
 * Blender MCP Server - Render Preview Tool
 * Uses async task execution to handle long renders without timing out.
 */

import { z } from 'zod';
import { readFile } from 'node:fs/promises';
import { extname } from 'node:path';
import { log } from '../utils/logger.js';
import { sessionManager } from '../sessions/manager.js';
import { taskManagerService } from '../tasks/manager.js';

export const renderPreviewSchema = {
    output_path: z.string().describe('Output .png/.jpg'),
    resolution: z.array(z.number().int().min(64).max(4096)).length(2).default([512, 512]).describe('[w,h]'),
    camera_angle: z.enum(['FRONT', 'TOP', 'SIDE', 'ISOMETRIC', 'CURRENT']).default('ISOMETRIC').describe('Angle'),
    samples: z.number().int().min(1).max(256).default(32).describe('Samples'),
    transparent: z.boolean().default(false).describe('Alpha'),
    async: z.boolean().default(false).describe('Return task_id immediately without waiting'),
};

export type RenderPreviewParams = {
    output_path: string;
    resolution: number[];
    camera_angle: 'FRONT' | 'TOP' | 'SIDE' | 'ISOMETRIC' | 'CURRENT';
    samples: number;
    transparent: boolean;
    async?: boolean;
};

interface RenderResponseData {
    output_path?: string;
    p?: string;
    resolution?: number[];
    res?: number[];
    render_time_seconds?: number;
    t?: number;
    file_size_kb?: number;
    kb?: number;
}

type RenderContentItem =
    | { type: 'text'; text: string }
    | { type: 'image'; data: string; mimeType: string };

export async function handleRenderPreview(params: RenderPreviewParams): Promise<{
    content: RenderContentItem[];
}> {
    log.debug('render', params);
    const bridge = sessionManager.getBridge();
    const payload = {
        output_path: params.output_path,
        resolution: params.resolution,
        camera_angle: params.camera_angle,
        samples: params.samples,
        transparent: params.transparent,
    };

    if (params.async) {
        const submitted = await taskManagerService.submit(bridge, 'render_preview', payload);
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

    const response = await bridge.executeLongRunning('render_preview', payload);

    if (response.success && response.data) {
        const d = response.data as RenderResponseData;
        const outputPath = d.output_path ?? d.p ?? params.output_path;
        const content: RenderContentItem[] = [{
            type: 'text',
            text: JSON.stringify({
                ok: 1,
                p: outputPath,
                res: d.resolution ?? d.res ?? params.resolution,
                t: d.render_time_seconds ?? d.t,
                kb: d.file_size_kb ?? d.kb,
            }),
        }];

        try {
            const imgBuf = await readFile(outputPath);
            const ext = extname(outputPath).toLowerCase();
            const mimeType = ext === '.jpg' || ext === '.jpeg' ? 'image/jpeg' : 'image/png';
            content.push({
                type: 'image',
                data: imgBuf.toString('base64'),
                mimeType,
            });
        } catch (err) {
            log.debug('render image read skipped', { outputPath, err: String(err) });
        }

        return { content };
    }

    return {
        content: [{
            type: 'text',
            text: JSON.stringify({ ok: 0, e: response.error }),
        }],
    };
}
