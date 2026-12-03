/**
 * Blender MCP Server - Primitives Tool
 * Token-optimized responses
 */

import { z } from 'zod';
import { log } from '../utils/logger.js';
import { sessionManager } from '../sessions/manager.js';

export const createPrimitiveSchema = {
    type: z.enum(['CUBE', 'SPHERE', 'CYLINDER', 'CONE', 'PLANE', 'TORUS', 'MONKEY', 'CIRCLE', 'GRID'])
        .describe('Primitive type'),
    name: z.string().optional().describe('Name'),
    size: z.number().min(0.01).max(100).default(1.0).describe('Size'),
    location: z.array(z.number()).length(3).default([0, 0, 0]).describe('[x,y,z]'),
    rotation: z.array(z.number()).length(3).default([0, 0, 0]).describe('[rx,ry,rz] radians'),
    segments: z.number().min(3).max(256).optional().describe('Segments'),
};

export type CreatePrimitiveParams = {
    type: 'CUBE' | 'SPHERE' | 'CYLINDER' | 'CONE' | 'PLANE' | 'TORUS' | 'MONKEY' | 'CIRCLE' | 'GRID';
    name?: string;
    size: number;
    location: number[];
    rotation: number[];
    segments?: number;
};

interface PrimitiveResponseData {
    name?: string;
    n?: string;
    type?: string;
    t?: string;
    location?: number[];
    l?: number[];
}

export async function handleCreatePrimitive(params: CreatePrimitiveParams): Promise<{
    content: Array<{ type: 'text'; text: string }>;
}> {
    log.debug('prim', params);

    const response = await sessionManager.getBridge().send('create_primitive', {
        primitive_type: params.type,
        name: params.name,
        size: params.size,
        location: params.location,
        rotation: params.rotation,
        segments: params.segments,
    });

    if (response.success && response.data) {
        const d = response.data as PrimitiveResponseData;
        return {
            content: [{
                type: 'text',
                text: JSON.stringify({
                    ok: 1,
                    n: d.name ?? d.n ?? params.name ?? params.type,
                    t: params.type,
                    l: d.location ?? d.l ?? params.location,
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
