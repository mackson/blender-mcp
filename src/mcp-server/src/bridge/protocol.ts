/**
 * Blender MCP Server - WebSocket Bridge Protocol v2.0
 *
 * Defines message formats for communication with Blender addon.
 */

import { z } from "zod";

export const PROTOCOL_VERSION = "2.0";

export const BlenderCommandTypeSchema = z.enum([
  "ping",
  "authenticate",
  "get_version",
  "run_script",
  "create_primitive",
  "apply_texture",
  "set_material",
  "get_scene_info",
  "export_model",
  "render_preview",
  "optimize_mesh",
  "generate_procedural",
  "bake_textures",
  "submit_task",
  "task_status",
  "task_list",
  "task_cancel",
  "session_info",
  "session_save",
  "session_checkpoint",
  "session_new",
  "session_open",
  "clear_scene",
  "delete_objects",
]);

export type BlenderCommandType = z.infer<typeof BlenderCommandTypeSchema>;

// Request schema
export const BlenderRequestSchema = z.object({
  id: z.string(),
  protocol_version: z.string().optional(),
  type: BlenderCommandTypeSchema,
  params: z.record(z.string(), z.unknown()).optional(),
  async: z.boolean().optional(),
  timeout_ms: z.number().positive().optional(),
});

export type BlenderRequest = z.infer<typeof BlenderRequestSchema>;

// Response schema - supports both standardized v2 format and legacy compact format
// Standardized v2: {id, protocol_version, success, data, error, _meta}
// Legacy compact: {id, ok, d, e}
export const BlenderResponseSchema = z
  .object({
    id: z.string(),
    protocol_version: z.string().optional(),
    success: z.boolean().optional(),
    ok: z.union([z.literal(0), z.literal(1)]).optional(),
    data: z.unknown().optional(),
    d: z.unknown().optional(),
    error: z
      .object({
        code: z.string(),
        message: z.string(),
        suggestion: z.string().optional(),
      })
      .optional(),
    e: z
      .object({
        c: z.string(),
        m: z.string(),
      })
      .optional(),
    _meta: z
      .object({
        duration_ms: z.number().optional(),
        truncated: z.boolean().optional(),
      })
      .optional(),
  })
  .transform((raw) => {
    return {
      id: raw.id,
      protocol_version: raw.protocol_version ?? PROTOCOL_VERSION,
      success: raw.success ?? raw.ok === 1,
      data: raw.data ?? raw.d,
      error:
        raw.error ?? (raw.e ? { code: raw.e.c, message: raw.e.m } : undefined),
      _meta: raw._meta,
    };
  });

export type BlenderResponse = {
  id: string;
  protocol_version?: string;
  success: boolean;
  data?: unknown;
  error?: { code: string; message: string; suggestion?: string };
  _meta?: { duration_ms?: number; truncated?: boolean };
};

export const TaskStatusEnum = z.enum([
  "QUEUED",
  "RUNNING",
  "COMPLETED",
  "FAILED",
  "CANCELLED",
]);

export type TaskStatus = z.infer<typeof TaskStatusEnum>;

export interface TaskInfo {
  task_id: string;
  command: string;
  status: TaskStatus;
  created_at: number;
  started_at?: number | null;
  completed_at?: number | null;
  duration_ms?: number;
  result?: unknown;
  error?: { code: string; message: string; suggestion?: string };
}

export interface CreatePrimitiveData {
  name: string;
  type: string;
  primitive_type?: string;
  location: number[];
}

export interface ExportModelData {
  output_path: string;
  format?: string;
  objects_count: number;
  file_size_kb: number;
}

export interface ApplyTextureData {
  object_name: string;
  material_name: string;
  texture_applied: boolean;
  uv_generated: boolean;
}

export interface SetMaterialData {
  object_name: string;
  material_name: string;
  preset: string;
}

export interface GenerateProceduralData {
  object_name: string;
  type: string;
  vertices: number;
  faces: number;
}

export interface OptimizeMeshData {
  object_name: string;
  original_vertices: number;
  original_faces: number;
  new_vertices: number;
  new_faces: number;
  reduction_percent: number;
}

export interface RenderPreviewData {
  output_path: string;
  resolution: number[];
  render_time_seconds: number;
  file_size_kb: number;
}

export interface BakeTexturesData {
  object_name: string;
  baked_maps: string[];
  output_dir: string;
  resolution: number;
  total_time_seconds: number;
}

export interface RunScriptData {
  output: unknown;
  result_type?: string;
}

export interface VersionData {
  blender_version: string;
  addon_version: string;
  scene_name: string;
  server_state?: string;
  transport?: string;
  protocol_version?: string;
  host?: string;
  port?: number;
  auth_required?: boolean;
  instance_id?: string;
}

export function createRequest(
  type: BlenderRequest["type"],
  params?: Record<string, unknown>,
  options?: { async?: boolean; timeoutMs?: number },
): BlenderRequest {
  return {
    id: `req_${Date.now()}_${Math.random().toString(36).substring(2, 9)}`,
    protocol_version: PROTOCOL_VERSION,
    type,
    params,
    ...(options?.async !== undefined ? { async: options.async } : {}),
    ...(options?.timeoutMs !== undefined ? { timeout_ms: options.timeoutMs } : {}),
  };
}

export function createSuccessResponse(
  requestId: string,
  data: unknown,
  meta?: { duration_ms?: number; truncated?: boolean },
): BlenderResponse {
  return {
    id: requestId,
    protocol_version: PROTOCOL_VERSION,
    success: true,
    data,
    _meta: meta,
  };
}

export function createErrorResponse(
  requestId: string,
  code: string,
  message: string,
  suggestion?: string,
): BlenderResponse {
  return {
    id: requestId,
    protocol_version: PROTOCOL_VERSION,
    success: false,
    error: {
      code,
      message,
      suggestion,
    },
  };
}
