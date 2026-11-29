import { pathToFileURL } from 'node:url';
import { serve } from '../../src/amadeus/node/bridge.mjs';
export * from '../../src/amadeus/node/bridge.mjs';
if (process.argv[1] && import.meta.url === pathToFileURL(process.argv[1]).href) {
  serve().catch(() => { process.exitCode = 1; });
}
