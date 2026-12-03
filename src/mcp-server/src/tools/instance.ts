/**
 * Blender MCP Server - Hybrid Multi-Instance Management Tool
 */

import { z } from 'zod';
import { sessionManager } from '../sessions/manager.js';
import { handleGetBlenderStatus } from './status.js';

export const instanceSchema = {
    action: z.enum(['list', 'register', 'unregister', 'select', 'status']).describe('Instance action'),
    id: z.string().optional().describe('Instance ID'),
    host: z.string().default('127.0.0.1').describe('Instance host'),
    port: z.number().int().min(1024).max(65535).optional().describe('Instance WebSocket port'),
    role: z.enum(['shared', 'isolated']).default('isolated').describe('Instance role in hybrid studio'),
    auth_token: z.string().optional().describe('Optional bearer token for instance'),
    label: z.string().optional().describe('Human-readable label'),
};

export type InstanceParams = {
    action: 'list' | 'register' | 'unregister' | 'select' | 'status';
    id?: string;
    host: string;
    port?: number;
    role: 'shared' | 'isolated';
    auth_token?: string;
    label?: string;
};

export async function handleInstance(params: InstanceParams): Promise<{
    content: Array<{ type: 'text'; text: string }>;
}> {
    if (params.action === 'list') {
        return {
            content: [{
                type: 'text',
                text: JSON.stringify({
                    ok: 1,
                    active_instance: sessionManager.activeInstanceId,
                    instances: sessionManager.listInstances(),
                }),
            }],
        };
    }

    if (params.action === 'status') {
        return handleGetBlenderStatus(params.id);
    }

    if (!params.id) {
        return {
            content: [{
                type: 'text',
                text: JSON.stringify({
                    ok: 0,
                    e: { code: 'INVALID_PARAMS', message: `id is required for action '${params.action}'` },
                }),
            }],
        };
    }

    if (params.action === 'register') {
        if (!params.port) {
            return {
                content: [{
                    type: 'text',
                    text: JSON.stringify({
                        ok: 0,
                        e: { code: 'INVALID_PARAMS', message: 'port is required to register an instance' },
                    }),
                }],
            };
        }
        const registered = sessionManager.registerInstance({
            id: params.id,
            host: params.host,
            port: params.port,
            role: params.role,
            authToken: params.auth_token,
            label: params.label,
        });
        return {
            content: [{
                type: 'text',
                text: JSON.stringify({
                    ok: 1,
                    registered: {
                        id: registered.id,
                        role: registered.role,
                        host: registered.host,
                        port: registered.port,
                        label: registered.label,
                    },
                }),
            }],
        };
    }

    if (params.action === 'unregister') {
        const removed = sessionManager.unregisterInstance(params.id);
        return {
            content: [{
                type: 'text',
                text: JSON.stringify(
                    removed
                        ? { ok: 1, unregistered: params.id, active_instance: sessionManager.activeInstanceId }
                        : { ok: 0, e: { code: 'CANNOT_UNREGISTER', message: `Cannot unregister '${params.id}'` } },
                ),
            }],
        };
    }

    try {
        const selected = sessionManager.selectInstance(params.id);
        return {
            content: [{
                type: 'text',
                text: JSON.stringify({
                    ok: 1,
                    active_instance: selected.id,
                    host: selected.host,
                    port: selected.port,
                    role: selected.role,
                }),
            }],
        };
    } catch (error) {
        return {
            content: [{
                type: 'text',
                text: JSON.stringify({
                    ok: 0,
                    e: { code: 'UNKNOWN_INSTANCE', message: error instanceof Error ? error.message : 'Unknown instance' },
                }),
            }],
        };
    }
}
