/**
 * Blender MCP Server - Tool Permission Guard
 *
 * Enforces permission tiers (read, write, destructive, script), allow/deny lists,
 * and optional confirmation checks for destructive operations.
 */

import { PermissionProfile, config } from '../utils/config.js';

export type PermissionTier = 'read' | 'write' | 'destructive' | 'script';

export interface PermissionCheckResult {
    allowed: boolean;
    code?: string;
    reason?: string;
    tier: PermissionTier;
}

export interface PermissionPolicy {
    profile: PermissionProfile;
    allowedTools?: Set<string>;
    deniedTools?: Set<string>;
    requireConfirmDestructive: boolean;
}

const TOOL_TIERS: Record<string, PermissionTier> = {
    status: 'read',
    scene: 'read',
    parse: 'read',
    blueprint: 'read',
    pipe: 'read',
    task: 'read',
    instance: 'read',
    session: 'read',
    prim: 'write',
    export: 'write',
    tex: 'write',
    mat: 'write',
    proc: 'write',
    opt: 'write',
    render: 'write',
    bake: 'write',
    gentex: 'write',
    sculpt: 'write',
    preview: 'write',
    run: 'script',
};

const PROFILE_ALLOWED_TIERS: Record<PermissionProfile, Set<PermissionTier>> = {
    readonly: new Set<PermissionTier>(['read']),
    standard: new Set<PermissionTier>(['read', 'write']),
    full: new Set<PermissionTier>(['read', 'write', 'destructive', 'script']),
};

export function resolveEffectiveTier(
    toolName: string,
    args?: Record<string, unknown>,
): PermissionTier {
    if (toolName === 'session' && args) {
        const action = String(args.action || '').toLowerCase();
        if (action === 'new' || action === 'open') {
            return 'destructive';
        }
        if (action === 'save' || action === 'checkpoint') {
            return 'write';
        }
        return 'read';
    }
    if (toolName === 'task' && args) {
        const action = String(args.action || '').toLowerCase();
        if (action === 'cancel') return 'write';
        return 'read';
    }
    if (toolName === 'instance' && args) {
        const action = String(args.action || '').toLowerCase();
        if (action === 'register' || action === 'unregister' || action === 'select') {
            return 'write';
        }
        return 'read';
    }
    return TOOL_TIERS[toolName] ?? 'write';
}

export class PermissionGuard {
    private policy: PermissionPolicy;

    constructor(policy?: Partial<PermissionPolicy>) {
        this.policy = {
            profile: policy?.profile ?? config.permissions.profile,
            allowedTools: policy?.allowedTools ?? config.permissions.allowedTools,
            deniedTools: policy?.deniedTools ?? config.permissions.deniedTools,
            requireConfirmDestructive:
                policy?.requireConfirmDestructive ?? config.permissions.requireConfirmDestructive,
        };
    }

    check(toolName: string, args?: Record<string, unknown>): PermissionCheckResult {
        const tier = resolveEffectiveTier(toolName, args);

        if (this.policy.deniedTools?.has(toolName)) {
            return {
                allowed: false,
                code: 'PERMISSION_DENIED',
                reason: `Tool '${toolName}' is explicitly denied by configuration`,
                tier,
            };
        }

        if (this.policy.allowedTools && !this.policy.allowedTools.has(toolName)) {
            return {
                allowed: false,
                code: 'PERMISSION_DENIED',
                reason: `Tool '${toolName}' is not in BLENDER_ALLOWED_TOOLS`,
                tier,
            };
        }

        const allowedTiers = PROFILE_ALLOWED_TIERS[this.policy.profile];
        if (!allowedTiers.has(tier)) {
            return {
                allowed: false,
                code: 'PERMISSION_DENIED',
                reason: `Tool '${toolName}' requires '${tier}' tier, blocked under '${this.policy.profile}' profile`,
                tier,
            };
        }

        if (
            tier === 'destructive' &&
            this.policy.requireConfirmDestructive &&
            args?.confirm !== true
        ) {
            return {
                allowed: false,
                code: 'CONFIRMATION_REQUIRED',
                reason: `Destructive operation on '${toolName}' requires confirm=true`,
                tier,
            };
        }

        return { allowed: true, tier };
    }
}

export const permissionGuard = new PermissionGuard();
