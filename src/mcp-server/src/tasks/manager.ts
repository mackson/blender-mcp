/**
 * Blender MCP Server - Async Task Manager Service
 */

import { BlenderBridge } from '../bridge/client.js';
import { BlenderCommandType, BlenderResponse, TaskInfo } from '../bridge/protocol.js';

export class TaskManagerService {
    async submit(
        bridge: BlenderBridge,
        command: BlenderCommandType,
        params?: Record<string, unknown>,
    ): Promise<BlenderResponse> {
        return bridge.send('submit_task', {
            command,
            params: params ?? {},
        });
    }

    async status(bridge: BlenderBridge, taskId: string): Promise<BlenderResponse> {
        return bridge.send('task_status', { task_id: taskId });
    }

    async list(
        bridge: BlenderBridge,
        options?: { limit?: number; status?: string },
    ): Promise<BlenderResponse> {
        return bridge.send('task_list', {
            limit: options?.limit ?? 20,
            ...(options?.status ? { status: options.status } : {}),
        });
    }

    async cancel(bridge: BlenderBridge, taskId: string): Promise<BlenderResponse> {
        return bridge.send('task_cancel', { task_id: taskId });
    }

    async waitForTask(
        bridge: BlenderBridge,
        taskId: string,
        timeoutMs: number = 60000,
        pollIntervalMs: number = 250,
    ): Promise<BlenderResponse> {
        const deadline = Date.now() + timeoutMs;
        let attempt = 0;

        while (Date.now() < deadline) {
            const resp = await this.status(bridge, taskId);
            if (!resp.success || !resp.data) {
                return resp;
            }
            const info = resp.data as TaskInfo;
            if (
                info.status === 'COMPLETED' ||
                info.status === 'FAILED' ||
                info.status === 'CANCELLED'
            ) {
                return resp;
            }
            const delay = Math.min(2000, pollIntervalMs + attempt * 100);
            attempt += 1;
            await new Promise((r) => setTimeout(r, delay));
        }

        return this.status(bridge, taskId);
    }
}

export const taskManagerService = new TaskManagerService();
