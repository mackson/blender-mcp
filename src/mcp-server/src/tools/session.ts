/**
 * Blender MCP Server - Session & Project Management Tool
 */

import { z } from 'zod';
import { sessionManager } from '../sessions/manager.js';

export const sessionSchema = {
    action: z.enum(['info', 'save', 'checkpoint', 'new', 'open']).describe('Session action'),
    filepath: z.string().optional().describe('.blend filepath for save/checkpoint/open'),
    label: z.string().optional().describe('Checkpoint label'),
    project_name: z.string().optional().describe('Project name for new session'),
    use_empty: z.boolean().default(false).describe('Start empty scene for new session'),
    confirm: z.boolean().optional().describe('Confirm destructive action (new/open)'),
    instance_id: z.string().optional().describe('Target Blender instance ID'),
};

export type SessionParams = {
    action: 'info' | 'save' | 'checkpoint' | 'new' | 'open';
    filepath?: string;
    label?: string;
    project_name?: string;
    use_empty: boolean;
    confirm?: boolean;
    instance_id?: string;
};

export async function handleSession(params: SessionParams): Promise<{
    content: Array<{ type: 'text'; text: string }>;
}> {
    try {
        let resp;
        switch (params.action) {
            case 'info':
                resp = await sessionManager.sessionInfo(params.instance_id);
                break;
            case 'save':
                resp = await sessionManager.sessionSave(params.filepath, params.instance_id);
                break;
            case 'checkpoint':
                resp = await sessionManager.sessionCheckpoint(
                    { label: params.label, filepath: params.filepath },
                    params.instance_id,
                );
                break;
            case 'new':
                resp = await sessionManager.sessionNew(
                    { project_name: params.project_name, use_empty: params.use_empty },
                    params.instance_id,
                );
                break;
            case 'open':
                if (!params.filepath) {
                    return {
                        content: [{
                            type: 'text',
                            text: JSON.stringify({
                                ok: 0,
                                e: { code: 'INVALID_PARAMS', message: 'filepath is required for session open' },
                            }),
                        }],
                    };
                }
                resp = await sessionManager.sessionOpen(params.filepath, params.instance_id);
                break;
        }

        return {
            content: [{
                type: 'text',
                text: JSON.stringify(resp.success ? { ok: 1, session: resp.data } : { ok: 0, e: resp.error }),
            }],
        };
    } catch (error) {
        return {
            content: [{
                type: 'text',
                text: JSON.stringify({
                    ok: 0,
                    e: { code: 'SESSION_ERROR', message: error instanceof Error ? error.message : 'Unknown error' },
                }),
            }],
        };
    }
}
