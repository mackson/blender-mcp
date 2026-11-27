/**
 * Blender MCP Server - Hybrid Session & Multi-Instance Manager
 *
 * Manages a shared default Blender instance plus optional isolated Blender instances.
 */

import { BlenderBridge, blenderBridge } from '../bridge/client.js';
import { BlenderResponse } from '../bridge/protocol.js';
import { InstanceConfig, config } from '../utils/config.js';

export interface ManagedInstance {
    id: string;
    role: 'shared' | 'isolated';
    host: string;
    port: number;
    label?: string;
    bridge: BlenderBridge;
}

export class SessionAndInstanceManager {
    private instances: Map<string, ManagedInstance> = new Map();
    private activeId: string;

    constructor(defaultBridge: BlenderBridge = blenderBridge) {
        const defaultId = defaultBridge.instanceId || 'default';
        this.activeId = defaultId;
        this.instances.set(defaultId, {
            id: defaultId,
            role: 'shared',
            host: defaultBridge.host,
            port: defaultBridge.port,
            label: 'Shared Studio Blender',
            bridge: defaultBridge,
        });

        for (const inst of config.instances) {
            if (!this.instances.has(inst.id)) {
                this.registerInstance(inst);
            }
        }
    }

    get activeInstanceId(): string {
        return this.activeId;
    }

    getBridge(instanceId?: string): BlenderBridge {
        const targetId = instanceId || this.activeId;
        const entry = this.instances.get(targetId);
        if (!entry) {
            throw new Error(`Unknown Blender instance: ${targetId}`);
        }
        return entry.bridge;
    }

    listInstances(): Array<{
        id: string;
        role: 'shared' | 'isolated';
        host: string;
        port: number;
        label?: string;
        active: boolean;
        connected: boolean;
        connection_state: string;
    }> {
        return Array.from(this.instances.values()).map((inst) => ({
            id: inst.id,
            role: inst.role,
            host: inst.host,
            port: inst.port,
            label: inst.label,
            active: inst.id === this.activeId,
            connected: inst.bridge.isConnected,
            connection_state: inst.bridge.connectionState,
        }));
    }

    registerInstance(cfg: InstanceConfig): ManagedInstance {
        const existing = this.instances.get(cfg.id);
        if (existing) {
            existing.bridge.disconnect();
        }
        const bridge = new BlenderBridge({
            instanceId: cfg.id,
            host: cfg.host,
            port: cfg.port,
            authToken: cfg.authToken,
            tokenFile: cfg.tokenFile,
        });
        const managed: ManagedInstance = {
            id: cfg.id,
            role: cfg.role,
            host: cfg.host,
            port: cfg.port,
            label: cfg.label,
            bridge,
        };
        this.instances.set(cfg.id, managed);
        return managed;
    }

    unregisterInstance(id: string): boolean {
        if (id === 'default' || this.instances.size <= 1) {
            return false;
        }
        const entry = this.instances.get(id);
        if (!entry) return false;
        entry.bridge.disconnect();
        this.instances.delete(id);
        if (this.activeId === id) {
            this.activeId = this.instances.keys().next().value || 'default';
        }
        return true;
    }

    selectInstance(id: string): ManagedInstance {
        const entry = this.instances.get(id);
        if (!entry) {
            throw new Error(`Unknown Blender instance: ${id}`);
        }
        this.activeId = id;
        return entry;
    }

    async sessionInfo(instanceId?: string): Promise<BlenderResponse> {
        return this.getBridge(instanceId).send('session_info');
    }

    async sessionSave(filepath?: string, instanceId?: string): Promise<BlenderResponse> {
        return this.getBridge(instanceId).send('session_save', filepath ? { filepath } : {});
    }

    async sessionCheckpoint(
        params?: { label?: string; filepath?: string },
        instanceId?: string,
    ): Promise<BlenderResponse> {
        return this.getBridge(instanceId).send('session_checkpoint', params ?? {});
    }

    async sessionNew(
        params?: { project_name?: string; use_empty?: boolean },
        instanceId?: string,
    ): Promise<BlenderResponse> {
        return this.getBridge(instanceId).send('session_new', params ?? {});
    }

    async sessionOpen(filepath: string, instanceId?: string): Promise<BlenderResponse> {
        return this.getBridge(instanceId).send('session_open', { filepath });
    }

    disconnectAll(): void {
        for (const inst of this.instances.values()) {
            inst.bridge.disconnect();
        }
    }
}

export const sessionManager = new SessionAndInstanceManager();
