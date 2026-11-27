/**
 * Blender MCP Server - Status Tool
 *
 * Tool to check Blender connection status, active instance, transport, and version.
 */

import { sessionManager } from '../sessions/manager.js';

export const statusToolDefinition = {
    name: 'get_blender_status',
    description: 'Check if Blender is connected and running. Returns version info and connection status.',
    inputSchema: {
        type: 'object' as const,
        properties: {},
        required: [] as string[],
    },
};

export async function handleGetBlenderStatus(instanceId?: string): Promise<{
    content: Array<{ type: 'text'; text: string }>;
}> {
    const startTime = Date.now();
    let bridge;
    try {
        bridge = sessionManager.getBridge(instanceId);
    } catch (error) {
        return {
            content: [{
                type: 'text',
                text: JSON.stringify({
                    connected: false,
                    error: {
                        code: 'UNKNOWN_INSTANCE',
                        message: error instanceof Error ? error.message : 'Unknown instance',
                    },
                }),
            }],
        };
    }

    if (!bridge.isConnected) {
        try {
            await bridge.connect();
        } catch (error) {
            return {
                content: [{
                    type: 'text',
                    text: JSON.stringify({
                        connected: false,
                        instance_id: bridge.instanceId,
                        endpoint: bridge.url,
                        connection_state: bridge.connectionState,
                        error: {
                            code: 'CONNECTION_FAILED',
                            message: error instanceof Error ? error.message : 'Cannot connect to Blender',
                            suggestion: 'Start Blender, enable MCP Connector v2, click Start Server, and ensure auth token matches',
                        },
                    }),
                }],
            };
        }
    }

    const response = await bridge.send('get_version');
    const durationMs = Date.now() - startTime;

    if (response.success) {
        return {
            content: [{
                type: 'text',
                text: JSON.stringify({
                    connected: true,
                    instance_id: bridge.instanceId,
                    endpoint: bridge.url,
                    connection_state: bridge.connectionState,
                    version: response.data,
                    latency_ms: durationMs,
                }),
            }],
        };
    }

    return {
        content: [{
            type: 'text',
            text: JSON.stringify({
                connected: false,
                instance_id: bridge.instanceId,
                endpoint: bridge.url,
                connection_state: bridge.connectionState,
                error: response.error,
            }),
        }],
    };
}
