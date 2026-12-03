/**
 * Blender MCP Server - Configuration
 */

import { execSync } from 'child_process';
import * as fs from 'fs';
import * as os from 'os';
import * as path from 'path';

export type PermissionProfile = 'full' | 'standard' | 'readonly';

export interface InstanceConfig {
    id: string;
    host: string;
    port: number;
    role: 'shared' | 'isolated';
    authToken?: string;
    tokenFile?: string;
    label?: string;
}

export interface Config {
    blender: {
        host: string;
        port: number;
        authToken?: string;
        tokenFile: string;
        instanceId: string;
    };
    timeouts: {
        connectMs: number;
        defaultMs: number;
        longOperationMs: number;
        heartbeatIntervalMs: number;
        heartbeatTimeoutMs: number;
    };
    reconnect: {
        enabled: boolean;
        initialDelayMs: number;
        maxDelayMs: number;
        maxRetries: number;
    };
    permissions: {
        profile: PermissionProfile;
        allowedTools?: Set<string>;
        deniedTools?: Set<string>;
        requireConfirmDestructive: boolean;
    };
    instances: InstanceConfig[];
    server: {
        name: string;
        version: string;
    };
    logging: {
        level: string;
    };
}

function getWslHostIp(): string | null {
    try {
        const isWsl = !!process.env.WSL_DISTRO_NAME;
        if (!isWsl) return null;

        const output = execSync("ip route show default | awk '{print $3}'", { encoding: 'utf-8' });
        const ip = output.trim();

        if (/^(\d{1,3}\.){3}\d{1,3}$/.test(ip)) {
            return ip;
        }
        return null;
    } catch {
        return null;
    }
}

export function defaultTokenFile(port: number): string {
    return path.join(os.homedir(), '.blender-mcp', `token-${port}`);
}

export function readTokenFromFile(tokenFile: string): string | undefined {
    try {
        if (!tokenFile || !fs.existsSync(tokenFile)) return undefined;
        const tok = fs.readFileSync(tokenFile, 'utf-8').trim();
        return tok || undefined;
    } catch {
        return undefined;
    }
}

function parseIntEnv(name: string, fallback: number): number {
    const raw = process.env[name];
    if (!raw) return fallback;
    const parsed = parseInt(raw, 10);
    return Number.isFinite(parsed) && parsed > 0 ? parsed : fallback;
}

function parseBoolEnv(name: string, fallback: boolean): boolean {
    const raw = process.env[name];
    if (raw === undefined) return fallback;
    return ['1', 'true', 'yes', 'on'].includes(raw.trim().toLowerCase());
}

function parseToolSet(raw?: string): Set<string> | undefined {
    if (!raw || !raw.trim()) return undefined;
    const items = raw
        .split(',')
        .map((s) => s.trim())
        .filter(Boolean);
    return items.length > 0 ? new Set(items) : undefined;
}

function parseInstancesEnv(defaultHost: string): InstanceConfig[] {
    const raw = process.env.BLENDER_INSTANCES;
    if (!raw || !raw.trim()) return [];
    try {
        const parsed = JSON.parse(raw);
        if (!Array.isArray(parsed)) return [];
        const out: InstanceConfig[] = [];
        for (const item of parsed) {
            if (!item || typeof item !== 'object') continue;
            const id = typeof item.id === 'string' && item.id.trim() ? item.id.trim() : undefined;
            const port = typeof item.port === 'number' ? item.port : parseInt(String(item.port || ''), 10);
            if (!id || !Number.isFinite(port) || port <= 0) continue;
            const host = typeof item.host === 'string' && item.host.trim() ? item.host.trim() : defaultHost;
            const role = item.role === 'shared' ? 'shared' : 'isolated';
            out.push({
                id,
                host,
                port,
                role,
                authToken: typeof item.authToken === 'string' ? item.authToken : undefined,
                tokenFile: typeof item.tokenFile === 'string' ? item.tokenFile : defaultTokenFile(port),
                label: typeof item.label === 'string' ? item.label : undefined,
            });
        }
        return out;
    } catch {
        return [];
    }
}

export function loadConfig(): Config {
    const wslHostIp = getWslHostIp();
    const host = process.env.BLENDER_HOST || wslHostIp || '127.0.0.1';
    const port = parseIntEnv('BLENDER_PORT', 9876);
    const tokenFile = process.env.BLENDER_TOKEN_FILE || process.env.BLENDER_MCP_TOKEN_FILE || defaultTokenFile(port);
    const envToken = (process.env.BLENDER_AUTH_TOKEN || process.env.BLENDER_MCP_TOKEN || '').trim() || undefined;

    const rawProfile = (process.env.BLENDER_PERMISSION_PROFILE || 'full').trim().toLowerCase();
    const profile: PermissionProfile =
        rawProfile === 'readonly' || rawProfile === 'standard' || rawProfile === 'full'
            ? rawProfile
            : 'full';

    return {
        blender: {
            host,
            port,
            authToken: envToken ?? readTokenFromFile(tokenFile),
            tokenFile,
            instanceId: (process.env.BLENDER_INSTANCE_ID || 'default').trim() || 'default',
        },
        timeouts: {
            connectMs: parseIntEnv('BLENDER_CONNECT_TIMEOUT_MS', 5000),
            defaultMs: parseIntEnv('BLENDER_REQUEST_TIMEOUT_MS', 30000),
            longOperationMs: parseIntEnv('BLENDER_LONG_TIMEOUT_MS', 300000),
            heartbeatIntervalMs: parseIntEnv('BLENDER_HEARTBEAT_INTERVAL_MS', 15000),
            heartbeatTimeoutMs: parseIntEnv('BLENDER_HEARTBEAT_TIMEOUT_MS', 10000),
        },
        reconnect: {
            enabled: parseBoolEnv('BLENDER_RECONNECT_ENABLED', true),
            initialDelayMs: parseIntEnv('BLENDER_RECONNECT_INITIAL_MS', 500),
            maxDelayMs: parseIntEnv('BLENDER_RECONNECT_MAX_MS', 15000),
            maxRetries: parseIntEnv('BLENDER_RECONNECT_MAX_RETRIES', 10),
        },
        permissions: {
            profile,
            allowedTools: parseToolSet(process.env.BLENDER_ALLOWED_TOOLS),
            deniedTools: parseToolSet(process.env.BLENDER_DENIED_TOOLS),
            requireConfirmDestructive: parseBoolEnv('BLENDER_REQUIRE_CONFIRM_DESTRUCTIVE', false),
        },
        instances: parseInstancesEnv(host),
        server: {
            name: 'blender-mcp',
            version: '2.2.0',
        },
        logging: {
            level: process.env.LOG_LEVEL || 'info',
        },
    };
}

export const config = loadConfig();
