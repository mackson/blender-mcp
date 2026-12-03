/**
 * Blender MCP Server - WebSocket Client
 *
 * Manages authenticated, auto-reconnecting WebSocket connection to Blender addon.
 */

import WebSocket from "ws";
import { log } from "../utils/logger.js";
import { config, defaultTokenFile, readTokenFromFile } from "../utils/config.js";
import {
  BlenderRequest,
  BlenderResponse,
  BlenderResponseSchema,
  TaskInfo,
  createRequest,
  createErrorResponse,
} from "./protocol.js";

export type ConnectionState =
  | "DISCONNECTED"
  | "CONNECTING"
  | "CONNECTED"
  | "RECONNECTING"
  | "CLOSED";

export interface BridgeOptions {
  instanceId?: string;
  host?: string;
  port?: number;
  authToken?: string;
  tokenFile?: string;
  connectTimeoutMs?: number;
  defaultTimeoutMs?: number;
  longOperationTimeoutMs?: number;
  heartbeatIntervalMs?: number;
  heartbeatTimeoutMs?: number;
  reconnectEnabled?: boolean;
  reconnectInitialDelayMs?: number;
  reconnectMaxDelayMs?: number;
  reconnectMaxRetries?: number;
}

export interface SendOptions {
  timeoutMs?: number;
  async?: boolean;
}

export interface ExecuteLongRunningOptions {
  waitTimeoutMs?: number;
  pollIntervalMs?: number;
}

type PendingRequest = {
  resolve: (response: BlenderResponse) => void;
  reject: (error: Error) => void;
  timeout: NodeJS.Timeout;
};

export class BlenderBridge {
  private ws: WebSocket | null = null;
  private pendingRequests: Map<string, PendingRequest> = new Map();
  private reconnectTimer: NodeJS.Timeout | null = null;
  private heartbeatTimer: NodeJS.Timeout | null = null;
  private pongTimer: NodeJS.Timeout | null = null;
  private isConnecting = false;
  private connectionPromise: Promise<void> | null = null;
  private reconnectAttempts = 0;
  private manuallyClosed = false;
  private state: ConnectionState = "DISCONNECTED";

  readonly instanceId: string;
  readonly host: string;
  readonly port: number;
  readonly url: string;
  private readonly explicitToken?: string;
  private readonly tokenFile: string;
  private readonly connectTimeoutMs: number;
  private readonly defaultTimeoutMs: number;
  private readonly longOperationTimeoutMs: number;
  private readonly heartbeatIntervalMs: number;
  private readonly heartbeatTimeoutMs: number;
  private readonly reconnectEnabled: boolean;
  private readonly reconnectInitialDelayMs: number;
  private readonly reconnectMaxDelayMs: number;
  private readonly reconnectMaxRetries: number;

  constructor(options?: BridgeOptions) {
    this.instanceId = options?.instanceId ?? config.blender.instanceId;
    this.host = options?.host ?? config.blender.host;
    this.port = options?.port ?? config.blender.port;
    this.url = `ws://${this.host}:${this.port}`;
    this.explicitToken = options?.authToken;
    this.tokenFile =
      options?.tokenFile ??
      (options?.port ? defaultTokenFile(options.port) : config.blender.tokenFile);
    this.connectTimeoutMs = options?.connectTimeoutMs ?? config.timeouts.connectMs;
    this.defaultTimeoutMs = options?.defaultTimeoutMs ?? config.timeouts.defaultMs;
    this.longOperationTimeoutMs =
      options?.longOperationTimeoutMs ?? config.timeouts.longOperationMs;
    this.heartbeatIntervalMs =
      options?.heartbeatIntervalMs ?? config.timeouts.heartbeatIntervalMs;
    this.heartbeatTimeoutMs =
      options?.heartbeatTimeoutMs ?? config.timeouts.heartbeatTimeoutMs;
    this.reconnectEnabled = options?.reconnectEnabled ?? config.reconnect.enabled;
    this.reconnectInitialDelayMs =
      options?.reconnectInitialDelayMs ?? config.reconnect.initialDelayMs;
    this.reconnectMaxDelayMs =
      options?.reconnectMaxDelayMs ?? config.reconnect.maxDelayMs;
    this.reconnectMaxRetries =
      options?.reconnectMaxRetries ?? config.reconnect.maxRetries;
  }

  get isConnected(): boolean {
    return this.ws !== null && this.ws.readyState === WebSocket.OPEN;
  }

  get connectionState(): ConnectionState {
    return this.state;
  }

  private resolveAuthToken(): string | undefined {
    if (this.explicitToken) return this.explicitToken;
    const fromFile = readTokenFromFile(this.tokenFile);
    if (fromFile) return fromFile;
    if (this.host === config.blender.host && this.port === config.blender.port) {
      return config.blender.authToken;
    }
    return undefined;
  }

  async connect(): Promise<void> {
    if (this.isConnected) {
      this.state = "CONNECTED";
      return;
    }

    if (this.isConnecting && this.connectionPromise) {
      return this.connectionPromise;
    }

    this.manuallyClosed = false;
    this.clearReconnectTimer();
    this.isConnecting = true;
    this.state = "CONNECTING";
    this.connectionPromise = this._doConnect();

    try {
      await this.connectionPromise;
    } finally {
      this.isConnecting = false;
      this.connectionPromise = null;
    }
  }

  private _doConnect(): Promise<void> {
    return new Promise((resolve, reject) => {
      log.info(`Connecting to Blender (${this.instanceId}) at ${this.url}...`);

      let settled = false;
      const failOnce = (err: Error) => {
        if (!settled) {
          settled = true;
          reject(err);
        }
      };

      try {
        const token = this.resolveAuthToken();
        const headers: Record<string, string> = {};
        if (token) {
          headers["Authorization"] = `Bearer ${token}`;
        }

        const ws = new WebSocket(this.url, { headers });
        this.ws = ws;

        const connectTimeout = setTimeout(() => {
          if (this.ws === ws) {
            ws.terminate();
          }
          this.state = "DISCONNECTED";
          failOnce(new Error(`Connection timeout to ${this.url}`));
        }, this.connectTimeoutMs);

        ws.on("open", () => {
          clearTimeout(connectTimeout);
          this.reconnectAttempts = 0;
          this.state = "CONNECTED";
          this.startHeartbeat();
          log.info(`Connected to Blender (${this.instanceId}) successfully`);
          if (!settled) {
            settled = true;
            resolve();
          }
        });

        ws.on("message", (data) => {
          this.handleMessage(data.toString());
        });

        ws.on("pong", () => {
          if (this.pongTimer) {
            clearTimeout(this.pongTimer);
            this.pongTimer = null;
          }
        });

        ws.on("close", (code, reasonBuf) => {
          clearTimeout(connectTimeout);
          this.stopHeartbeat();
          const reason = reasonBuf ? reasonBuf.toString() : "";
          log.warn(`Disconnected from Blender (${this.instanceId})`, {
            code,
            reason,
          });
          if (this.ws === ws) {
            this.ws = null;
          }
          this.rejectAllPending("Connection closed");

          if (!settled) {
            this.state = "DISCONNECTED";
            failOnce(new Error(`Connection closed (${code}) ${reason}`.trim()));
            return;
          }

          if (!this.manuallyClosed && code !== 4001) {
            this.scheduleReconnect();
          } else {
            this.state = this.manuallyClosed ? "CLOSED" : "DISCONNECTED";
          }
        });

        ws.on("error", (error) => {
          clearTimeout(connectTimeout);
          this.stopHeartbeat();
          log.error(`WebSocket error (${this.instanceId})`, {
            message: error.message,
          });
          if (this.ws === ws) {
            this.ws = null;
          }
          this.state = "DISCONNECTED";
          failOnce(error);
        });
      } catch (error) {
        this.state = "DISCONNECTED";
        failOnce(error instanceof Error ? error : new Error(String(error)));
      }
    });
  }

  private startHeartbeat(): void {
    this.stopHeartbeat();
    if (this.heartbeatIntervalMs <= 0) return;

    this.heartbeatTimer = setInterval(() => {
      if (!this.ws || this.ws.readyState !== WebSocket.OPEN) return;
      try {
        this.ws.ping();
        if (this.pongTimer) clearTimeout(this.pongTimer);
        this.pongTimer = setTimeout(() => {
          log.warn(`Heartbeat pong timeout for ${this.instanceId}; terminating`);
          this.ws?.terminate();
        }, this.heartbeatTimeoutMs);
        this.pongTimer.unref?.();
      } catch (err) {
        log.debug("Heartbeat ping failed", {
          error: err instanceof Error ? err.message : String(err),
        });
      }
    }, this.heartbeatIntervalMs);
    this.heartbeatTimer.unref?.();
  }

  private stopHeartbeat(): void {
    if (this.heartbeatTimer) {
      clearInterval(this.heartbeatTimer);
      this.heartbeatTimer = null;
    }
    if (this.pongTimer) {
      clearTimeout(this.pongTimer);
      this.pongTimer = null;
    }
  }

  private clearReconnectTimer(): void {
    if (this.reconnectTimer) {
      clearTimeout(this.reconnectTimer);
      this.reconnectTimer = null;
    }
  }

  private scheduleReconnect(): void {
    if (!this.reconnectEnabled || this.manuallyClosed) {
      this.state = "DISCONNECTED";
      return;
    }
    if (this.reconnectAttempts >= this.reconnectMaxRetries) {
      log.warn(`Max reconnect attempts reached for ${this.instanceId}`);
      this.state = "DISCONNECTED";
      return;
    }
    if (this.reconnectTimer) return;

    const exp = Math.min(
      this.reconnectMaxDelayMs,
      this.reconnectInitialDelayMs * Math.pow(2, this.reconnectAttempts),
    );
    const jitter = Math.floor(Math.random() * Math.min(250, exp * 0.2));
    const delay = exp + jitter;
    this.reconnectAttempts += 1;
    this.state = "RECONNECTING";

    log.info(
      `Scheduling reconnect #${this.reconnectAttempts} for ${this.instanceId} in ${delay}ms`,
    );
    this.reconnectTimer = setTimeout(() => {
      this.reconnectTimer = null;
      if (this.manuallyClosed || this.isConnected) return;
      this.connect().catch(() => {
        if (!this.manuallyClosed) {
          this.scheduleReconnect();
        }
      });
    }, delay);
    this.reconnectTimer.unref?.();
  }

  disconnect(): void {
    this.manuallyClosed = true;
    this.clearReconnectTimer();
    this.stopHeartbeat();
    this.state = "CLOSED";

    if (this.ws) {
      try {
        this.ws.close(1000, "Client disconnecting");
      } catch {
        this.ws.terminate();
      }
      this.ws = null;
    }

    this.rejectAllPending("Disconnected");
  }

  async send(
    type: BlenderRequest["type"],
    params?: Record<string, unknown>,
    options?: SendOptions,
  ): Promise<BlenderResponse> {
    if (!this.isConnected) {
      try {
        await this.connect();
      } catch (error) {
        return createErrorResponse(
          "no_connection",
          "CONNECTION_FAILED",
          `Cannot connect to Blender (${this.instanceId}) at ${this.url}: ${
            error instanceof Error ? error.message : "Unknown error"
          }`,
          "Make sure Blender is running with the MCP addon enabled and server started",
        );
      }
    }

    const timeoutMs = options?.timeoutMs ?? this.defaultTimeoutMs;
    // Give Blender time to report a queued cancellation or a running task ID
    // before the gateway's own request timer expires.
    const blenderTimeoutMs = Math.max(1, timeoutMs - Math.min(2000, timeoutMs / 10));
    const request = createRequest(type, params, {
      async: options?.async,
      timeoutMs: blenderTimeoutMs,
    });

    return new Promise((resolve, reject) => {
      const timeout = setTimeout(() => {
        this.pendingRequests.delete(request.id);
        resolve(
          createErrorResponse(
            request.id,
            "TIMEOUT",
            `Request timed out after ${timeoutMs}ms`,
            "For long operations like render or bake, use async=true or the task tool.",
          ),
        );
      }, timeoutMs);

      this.pendingRequests.set(request.id, { resolve, reject, timeout });

      try {
        const message = JSON.stringify(request);
        log.debug(`Sending request: ${type}`, {
          id: request.id,
          instanceId: this.instanceId,
        });
        this.ws!.send(message);
      } catch (error) {
        clearTimeout(timeout);
        this.pendingRequests.delete(request.id);
        resolve(
          createErrorResponse(
            request.id,
            "SEND_FAILED",
            `Failed to send request: ${error instanceof Error ? error.message : "Unknown error"}`,
            "Check Blender connection",
          ),
        );
      }
    });
  }

  /**
   * Submit a potentially long-running operation as an async task and poll until
   * completion or waitTimeoutMs, returning an in-progress task handoff if still running.
   */
  async executeLongRunning(
    type: BlenderRequest["type"],
    params?: Record<string, unknown>,
    options?: ExecuteLongRunningOptions,
  ): Promise<BlenderResponse> {
    const submitResp = await this.send("submit_task", {
      command: type,
      params: params ?? {},
    });

    if (!submitResp.success || !submitResp.data) {
      return submitResp;
    }

    const submitted = submitResp.data as TaskInfo;
    const taskId = submitted.task_id;
    const waitTimeoutMs = options?.waitTimeoutMs ?? this.longOperationTimeoutMs;
    const basePollMs = options?.pollIntervalMs ?? 250;
    const deadline = Date.now() + waitTimeoutMs;
    let attempt = 0;

    while (Date.now() < deadline) {
      const statusResp = await this.send("task_status", { task_id: taskId });
      if (!statusResp.success || !statusResp.data) {
        return statusResp;
      }
      const task = statusResp.data as TaskInfo;
      if (task.status === "COMPLETED") {
        return {
          id: submitResp.id,
          protocol_version: submitResp.protocol_version,
          success: true,
          data: task.result,
          _meta: task.duration_ms ? { duration_ms: task.duration_ms } : undefined,
        };
      }
      if (task.status === "FAILED") {
        return createErrorResponse(
          submitResp.id,
          task.error?.code ?? "TASK_FAILED",
          task.error?.message ?? "Async task failed",
          task.error?.suggestion,
        );
      }
      if (task.status === "CANCELLED") {
        return createErrorResponse(
          submitResp.id,
          "TASK_CANCELLED",
          `Task ${taskId} was cancelled`,
        );
      }

      const sleepMs = Math.min(2000, basePollMs + attempt * 100);
      attempt += 1;
      await new Promise((r) => setTimeout(r, sleepMs));
    }

    return createErrorResponse(
      submitResp.id,
      "TASK_STILL_RUNNING",
      `Task ${taskId} is still running after ${waitTimeoutMs}ms`,
      `Poll task({action:"status", task_id:"${taskId}"}) to retrieve the final result.`,
    );
  }

  private handleMessage(data: string): void {
    try {
      const parsed = JSON.parse(data);
      const result = BlenderResponseSchema.safeParse(parsed);

      if (!result.success) {
        log.warn("Invalid response from Blender", {
          errors: result.error.issues,
        });
        return;
      }

      const response = result.data;
      const pending = this.pendingRequests.get(response.id);

      if (pending) {
        clearTimeout(pending.timeout);
        this.pendingRequests.delete(response.id);
        pending.resolve(response);
        log.debug(`Response received for ${response.id}`, {
          success: response.success,
        });
      } else {
        log.warn(`Received response for unknown request: ${response.id}`);
      }
    } catch (error) {
      log.error("Failed to parse Blender response", {
        error: error instanceof Error ? error.message : "Unknown error",
      });
    }
  }

  private rejectAllPending(reason: string): void {
    for (const [id, pending] of this.pendingRequests) {
      clearTimeout(pending.timeout);
      pending.resolve(
        createErrorResponse(id, "DISCONNECTED", reason, "Reconnect to Blender"),
      );
    }
    this.pendingRequests.clear();
  }

  async ping(): Promise<boolean> {
    if (!this.isConnected) {
      return false;
    }

    try {
      const response = await this.send("ping");
      return response.success;
    } catch {
      return false;
    }
  }
}

export const blenderBridge = new BlenderBridge();
