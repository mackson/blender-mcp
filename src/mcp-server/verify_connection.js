import WebSocket from 'ws';
import { execSync } from 'child_process';

// Recalculate IP just to be sure we match the logic
try {
    const output = execSync("ip route show default | awk '{print $3}'", { encoding: 'utf-8' });
    const ip = output.trim();
    console.log(`Detected IP: ${ip}`);
    
    const url = `ws://${ip}:9876`;
    console.log(`Connecting to: ${url}`);
    
    const ws = new WebSocket(url);
    
    ws.on('open', () => {
        console.log('SUCCESS: Connected to Blender via WebSocket!');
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

} catch (e) {
    console.error('Script error:', e);
}
