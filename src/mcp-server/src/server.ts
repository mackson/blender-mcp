/**
 * Blender MCP Server - Main Server Setup
 *
 * Creates and configures the MCP server with all tools, permission checks,
 * async task management, and hybrid session/instance routing.
 */

import { McpServer } from '@modelcontextprotocol/sdk/server/mcp.js';
import { z } from 'zod';
import { log } from './utils/logger.js';
import { config } from './utils/config.js';
import { permissionGuard } from './security/permissions.js';
import { sessionManager } from './sessions/manager.js';
import { taskManagerService } from './tasks/manager.js';
import {
    handleGetBlenderStatus,
    createPrimitiveSchema,
    handleCreatePrimitive,
    exportModelSchema,
    handleExportModel,
    applyTextureSchema,
    handleApplyTexture,
    setMaterialSchema,
    handleSetMaterial,
    generateProceduralSchema,
    handleGenerateProcedural,
    optimizeMeshSchema,
    handleOptimizeMesh,
    renderPreviewSchema,
    handleRenderPreview,
    bakeTexturesSchema,
    handleBakeTextures,
    genTexSchema,
    handleGenTex,
    pipelineSchema,
    handlePipeline,
    parseSchema,
    handleParse,
    blueprintSchema,
    handleBlueprint,
    sculptSchema,
    handleSculpt,
    previewSchema,
    handlePreview,
    taskSchema,
    handleTask,
    sessionSchema,
    handleSession,
    instanceSchema,
    handleInstance,
} from './tools/index.js';

type ToolResult = {
    content: Array<
        | { type: 'text'; text: string }
        | { type: 'image'; data: string; mimeType: string }
    >;
};

function withPermission<T extends Record<string, unknown>>(
    toolName: string,
    handler: (params: T) => Promise<ToolResult>,
): (params: T) => Promise<ToolResult> {
    return async (params: T) => {
        const perm = permissionGuard.check(toolName, params);
        if (!perm.allowed) {
            return {
                content: [{
                    type: 'text',
                    text: JSON.stringify({
                        ok: 0,
                        e: {
                            code: perm.code || 'PERMISSION_DENIED',
                            message: perm.reason || `Tool '${toolName}' is denied`,
                            tier: perm.tier,
                        },
                    }),
                }],
            };
        }
        return handler(params);
    };
}

export function createServer(): McpServer {
    log.info('Creating MCP server...', {
        name: config.server.name,
        version: config.server.version,
        profile: config.permissions.profile,
    });

    const server = new McpServer({
        name: config.server.name,
        version: config.server.version,
    });

    registerTools(server);

    log.info('MCP server created successfully');
    return server;
}

function registerTools(server: McpServer): void {
    log.info('Registering tools...');

    // Tool 1: status - Check Blender connection
    server.tool(
        'status',
        'Check Blender connection. Returns version, transport, server state, and active instance.',
        {},
        withPermission('status', async () => {
            log.debug('Executing: status');
            return handleGetBlenderStatus();
        }),
    );

    // Tool 2: scene - List objects in scene
    server.tool(
        'scene',
        'List objects in Blender scene with pagination.',
        {
            limit: z.number().min(1).max(100).default(20).describe('Max objects'),
            offset: z.number().min(0).default(0).describe('Offset'),
            type: z.enum(['ALL', 'MESH', 'LIGHT', 'CAMERA', 'EMPTY']).default('ALL').describe('Filter type'),
            v: z.enum(['min', 'std', 'full']).default('std').describe('Verbosity'),
        },
        withPermission('scene', async (params) => {
            log.debug('Executing: scene', params);
            return handleGetSceneInfo({
                limit: params.limit,
                offset: params.offset,
                filter_type: params.type,
                verbosity: params.v === 'min' ? 'minimal' : params.v === 'full' ? 'detailed' : 'standard',
            });
        }),
    );

    // Tool 3: prim - Create primitive shapes
    server.tool(
        'prim',
        'Create 3D primitive (CUBE/SPHERE/CYLINDER/CONE/PLANE/TORUS/MONKEY/CIRCLE/GRID).',
        createPrimitiveSchema,
        withPermission('prim', async (params) => handleCreatePrimitive(params)),
    );

    // Tool 4: export - Export model to file
    server.tool(
        'export',
        'Export model to FBX/GLB/GLTF/OBJ format.',
        exportModelSchema,
        withPermission('export', async (params) => handleExportModel(params)),
    );

    // Tool 5: tex - Apply texture to object
    server.tool(
        'tex',
        'Apply image texture to object. Auto-generates UVs if needed.',
        applyTextureSchema,
        withPermission('tex', async (params) => handleApplyTexture(params)),
    );

    // Tool 6: mat - Apply material preset
    server.tool(
        'mat',
        'Apply material preset (METALLIC/PLASTIC/GLASS/WOOD/STONE/FABRIC/EMISSIVE/MATTE) with color.',
        setMaterialSchema,
        withPermission('mat', async (params) => handleSetMaterial(params)),
    );

    // Tool 7: proc - Generate procedural objects
    server.tool(
        'proc',
        'Generate procedural TREE/ROCK/TERRAIN/BUILDING with style (LOW_POLY/REALISTIC/STYLIZED).',
        generateProceduralSchema,
        withPermission('proc', async (params) => handleGenerateProcedural(params)),
    );

    // Tool 8: opt - Optimize mesh (reduce polys)
    server.tool(
        'opt',
        'Reduce polygon count. Params: object_name, target_ratio (0.1-1.0).',
        optimizeMeshSchema,
        withPermission('opt', async (params) => handleOptimizeMesh(params)),
    );

    // Tool 9: render - Render scene preview
    server.tool(
        'render',
        'Render scene to image. Angles: FRONT/TOP/SIDE/ISOMETRIC/CURRENT. Supports async=true for task tracking.',
        renderPreviewSchema,
        withPermission('render', async (params) => handleRenderPreview(params)),
    );

    // Tool 10: bake - Bake textures for game engine
    server.tool(
        'bake',
        'Bake textures for Unity/Unreal. Types: DIFFUSE/NORMAL/AO/ROUGHNESS/METALLIC/COMBINED/EMIT/SHADOW. Requires UV map.',
        bakeTexturesSchema,
        withPermission('bake', async (params) => handleBakeTextures(params)),
    );

    // Tool 11: gentex - Generate/Apply texture from AI or URL
    server.tool(
        'gentex',
        `Apply texture from path/URL. WORKFLOW: 1) Use generate_image to create texture 2) Use gentex with artifacts path.
Params: n=object, src=path/URL, uv=AUTO/BOX/SPHERE/CYLINDER, tile=[x,y]`,
        genTexSchema,
        withPermission('gentex', async (params) => handleGenTex(params)),
    );

    // Tool 12: pipe - Step-by-step workflow orchestrator
    server.tool(
        'pipe',
        `IMPORTANT: Use this FIRST for complex tasks! Creates step-by-step workflow.
Actions: start(task="description"), next(id="pipe_xxx"), back, status, cancel.`,
        pipelineSchema,
        withPermission('pipe', async (params) => handlePipeline(params)),
    );

    // Tool 13: parse - Analyze prompt and return structured breakdown
    server.tool(
        'parse',
        'Analyze user prompt and extract structured objects, materials, textures, bake/export settings, and execution plan.',
        parseSchema,
        withPermission('parse', async (params) => handleParse(params)),
    );

    // Tool 14: blueprint - Get structural breakdown for complex models
    server.tool(
        'blueprint',
        'Get structural breakdown for complex models (BUILDING, WEAPON, VEHICLE, ROBOT) + generated Python code.',
        blueprintSchema,
        withPermission('blueprint', async (params) => handleBlueprint(params)),
    );

    // Tool 15: sculpt - AI-assisted mesh modification
    server.tool(
        'sculpt',
        'Modify mesh geometry with AI-assisted operations (smooth, horn, nose, eye, stretch, pinch, bevel, noise).',
        sculptSchema,
        withPermission('sculpt', async (params) => handleSculpt(params)),
    );

    // Tool 16: preview - Quick viewport capture for AI vision
    server.tool(
        'preview',
        'Quick viewport render for AI to SEE the scene. Returns image path.',
        previewSchema,
        withPermission('preview', async (params) => handlePreview(params)),
    );

    // Tool 17: run - Execute Python script DIRECTLY in Blender
    server.tool(
        'run',
        `Execute Python code directly in Blender (subject to addon script policy).
L library available: L.cube, L.sphere, L.cyl, L.cone, L.plane, L.table, L.chair, L.shelf, L.room, L.tree, L.rock, L.clear, L.mat, L.move, L.rot, L.scale, L.dup.
Also available: bpy, math, random.`,
        {
            s: z.string().describe('Python code to execute. Use L.func() or bpy. Set result="msg" for output.'),
            async: z.boolean().default(false).describe('Return task_id immediately without waiting'),
        },
        withPermission('run', async (params) => {
            log.debug('Executing: run', { len: params.s.length, async: params.async });
            const bridge = sessionManager.getBridge();
            if (params.async) {
                const submitted = await taskManagerService.submit(bridge, 'run_script', { script: params.s });
                return {
                    content: [{
                        type: 'text',
                        text: JSON.stringify(
                            submitted.success
                                ? { ok: 1, async: true, task: submitted.data }
                                : { ok: 0, err: submitted.error },
                        ),
                    }],
                };
            }

            const response = await bridge.send('run_script', { script: params.s });
            if (response.success) {
                const d = response.data as { output?: unknown; out?: unknown } | undefined;
                return {
                    content: [{
                        type: 'text',
                        text: JSON.stringify({ ok: 1, out: d?.output ?? d?.out ?? 'done' }),
                    }],
                };
            }
            return {
                content: [{
                    type: 'text',
                    text: JSON.stringify({ ok: 0, err: response.error }),
                }],
            };
        }),
    );

    // Tool 18: task - Manage asynchronous Blender tasks
    server.tool(
        'task',
        'Inspect, wait for, list, or cancel asynchronous Blender tasks (status/list/cancel/wait).',
        taskSchema,
        withPermission('task', async (params) => handleTask(params)),
    );

    // Tool 19: session - Manage Blender project sessions & checkpoints
    server.tool(
        'session',
        'Manage Blender project sessions and checkpoints (info/save/checkpoint/new/open).',
        sessionSchema,
        withPermission('session', async (params) => handleSession(params)),
    );

    // Tool 20: instance - Manage hybrid multi-instance Blender runtimes
    server.tool(
        'instance',
        'Manage shared and isolated Blender instances in hybrid studio mode (list/register/unregister/select/status).',
        instanceSchema,
        withPermission('instance', async (params) => handleInstance(params)),
    );

    log.info('Tools registered', { count: 20 });
}

async function handleGetSceneInfo(params: {
    limit: number;
    offset: number;
    filter_type: string;
    verbosity: string;
}): Promise<ToolResult> {
    const response = await sessionManager.getBridge().send('get_scene_info', params);

    return {
        content: [{
            type: 'text',
            text: JSON.stringify(response.success ? response.data : { error: response.error }),
        }],
    };
}

export function setupGracefulShutdown(): void {
    const shutdown = () => {
        log.info('Shutting down...');
        sessionManager.disconnectAll();
        process.exit(0);
    };

    process.on('SIGINT', shutdown);
    process.on('SIGTERM', shutdown);
}
