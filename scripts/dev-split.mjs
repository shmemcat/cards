import { resolve } from 'node:path';
import { existsSync } from 'node:fs';
import { root, startNativeStack } from './split-stack.mjs';

let stack,
  stopping = false;
const controller = new AbortController();
async function close(code = 0) {
  if (stopping) return;
  stopping = true;
  controller.abort();
  await stack?.close();
  process.exitCode = code;
}
for (const signal of ['SIGINT', 'SIGTERM']) process.once(signal, () => void close());
try {
  stack = await startNativeStack({
    directory: resolve(root, '.local/split-dev'),
    ports: { gateway: 3000, accounts: 5100, hearts: 5101, euchre: 5102, golf: 5103, handandfoot: 5104, blackjack: 5105, score: 5106 },
    golf: existsSync(resolve(root, '../golf/api/pyproject.toml')),
    handandfoot: existsSync(resolve(root, '../handandfoot/api/pyproject.toml')),
    blackjack: existsSync(resolve(root, '../blackjack/api/pyproject.toml')),
    score: existsSync(resolve(root, '../score/api/pyproject.toml')),
    web: true,
    webPorts: {
      hearts: 3001,
      euchre: 3002,
      ...(existsSync(resolve(root, '../golf/web/package.json')) ? { golf: 3003 } : {}),
      ...(existsSync(resolve(root, '../handandfoot/web/package.json')) ? { handandfoot: 3004 } : {}),
      ...(existsSync(resolve(root, '../blackjack/web/package.json')) ? { blackjack: 3005 } : {}),
      ...(existsSync(resolve(root, '../score/web/package.json')) ? { score: 3006 } : {}),
    },
    echo: true,
    signal: controller.signal,
    onCreated: (value) => {
      stack = value;
    },
  });
  if (stopping) await stack.close();
  else {
    console.log('Split Cards stack: http://localhost:3000/');
    console.log('Local inbox: http://localhost:3000/__dev/mail/');
    console.log('Separate test data: Cards/.local/split-dev/');
    for (const [role, service] of stack.running)
      service.completed.then(() => {
        if (!stopping) {
          console.error(`${role} stopped.`);
          void close(1);
        }
      });
  }
} catch (error) {
  if (!stopping) console.error(error.message);
  await close(1);
}
