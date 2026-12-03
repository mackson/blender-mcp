import WebSocket from 'ws';
import { execSync } from 'child_process';
import fs from 'fs';
import os from 'os';
import path from 'path';

const hostArg = process.env.BLENDER_HOST;
const port = parseInt(process.env.BLENDER_PORT || '9876', 10);
const tokenFile = process.env.BLENDER_TOKEN_FILE || path.join(os.homedir(), '.blender-mcp', `token-${port}`);
const token =
    process.env.BLENDER_AUTH_TOKEN ||
    process.env.BLENDER_MCP_TOKEN ||
    (fs.existsSync(tokenFile) ? fs.readFileSync(tokenFile, 'utf-8').trim() : undefined);

let host = hostArg || '127.0.0.1';
if (!hostArg && process.env.WSL_DISTRO_NAME) {
    try {
        const output = execSync("ip route show default | awk '{print $3}'", { encoding: 'utf-8' });
        const ip = output.trim();
        if (ip) host = ip;
    } catch {
        // Fallback to 127.0.0.1
    }
}

const url = `ws://${host}:${port}`;
console.log(`Connecting to: ${url}`);

const headers = token ? { Authorization: `Bearer ${token}` } : {};
const ws = new WebSocket(url, { headers });

ws.on('open', () => {
    console.log('SUCCESS: Connected to Blender via WebSocket!');
    ws.send(JSON.stringify({ id: 'verify_1', protocol_version: '2.0', type: 'get_version', params: {} }));
});

ws.on('message', (data) => {
    console.log('RESPONSE:', data.toString());
    ws.close();
    process.exit(0);
});

ws.on('error', (err) => {
    console.error('ERROR: Connection failed:', err.message);
    process.exit(1);
});

setTimeout(() => {
    console.log('TIMEOUT: Connection timed out');
    ws.terminate();
    process.exit(1);
}, 5000);
