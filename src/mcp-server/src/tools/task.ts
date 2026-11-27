/**
 * Blender MCP Server - Async Task Tool
 */

import { z } from 'zod';
import { sessionManager } from '../sessions/manager.js';
import { taskManagerService } from '../tasks/manager.js';

export const taskSchema = {
    action: z.enum(['status', 'list', 'cancel', 'wait']).describe('Task action'),
    task_id: z.string().optional().describe('Task ID (required for status/cancel/wait)'),
    status: z.enum(['QUEUED', 'RUNNING', 'COMPLETED', 'FAILED', 'CANCELLED']).optional().describe('Filter for list'),
    limit: z.number().int().min(1).max(100).default(20).describe('Max tasks for list'),
    timeout_ms: z.number().int().min(500).max(300000).default(60000).describe('Wait timeout in ms'),
    instance_id: z.string().optional().describe('Target Blender instance ID'),
};

export type TaskParams = {
    action: 'status' | 'list' | 'cancel' | 'wait';
    task_id?: string;
    status?: 'QUEUED' | 'RUNNING' | 'COMPLETED' | 'FAILED' | 'CANCELLED';
    limit: number;
    timeout_ms: number;
    instance_id?: string;
};

export async function handleTask(params: TaskParams): Promise<{
    content: Array<{ type: 'text'; text: string }>;
}> {
    let bridge;
    try {
        bridge = sessionManager.getBridge(params.instance_id);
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

    if (params.action === 'list') {
        const resp = await taskManagerService.list(bridge, {
            limit: params.limit,
            status: params.status,
        });
        return {
            content: [{
                type: 'text',
                text: JSON.stringify(resp.success ? { ok: 1, ...(resp.data as object) } : { ok: 0, e: resp.error }),
            }],
        };
    }

    if (!params.task_id) {
        return {
            content: [{
                type: 'text',
                text: JSON.stringify({
                    ok: 0,
                    e: { code: 'INVALID_PARAMS', message: `task_id is required for action '${params.action}'` },
                }),
            }],
        };
    }

    if (params.action === 'status') {
        const resp = await taskManagerService.status(bridge, params.task_id);
        return {
            content: [{
                type: 'text',
                text: JSON.stringify(resp.success ? { ok: 1, task: resp.data } : { ok: 0, e: resp.error }),
            }],
        };
    }

    if (params.action === 'cancel') {
        const resp = await taskManagerService.cancel(bridge, params.task_id);
        return {
            content: [{
                type: 'text',
                text: JSON.stringify(resp.success ? { ok: 1, task: resp.data } : { ok: 0, e: resp.error }),
            }],
        };
    }

    const resp = await taskManagerService.waitForTask(bridge, params.task_id, params.timeout_ms);
    return {
        content: [{
            type: 'text',
            text: JSON.stringify(resp.success ? { ok: 1, task: resp.data } : { ok: 0, e: resp.error }),
        }],
    };
}
