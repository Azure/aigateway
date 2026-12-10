// Generates the themable SVG diagrams in labs/assets/diagrams. Run: npm run diagrams
import { mkdir, writeFile } from 'node:fs/promises';
import { dirname, join } from 'node:path';
import { fileURLToPath } from 'node:url';
import { warnings } from './diagrams/lib.mjs';
import * as setA from './diagrams/set-a.mjs';
import * as setB from './diagrams/set-b.mjs';
import * as setC from './diagrams/set-c.mjs';
import * as setL26 from './diagrams/set-l26.mjs';
import * as setL27 from './diagrams/set-l27.mjs';
import * as setL28 from './diagrams/set-l28.mjs';
import * as setL29 from './diagrams/set-l29.mjs';
import * as setL30 from './diagrams/set-l30.mjs';
import * as setL31 from './diagrams/set-l31.mjs';
import * as setL32 from './diagrams/set-l32.mjs';
import * as setL33 from './diagrams/set-l33.mjs';
import * as setL34 from './diagrams/set-l34.mjs';
import * as setL35 from './diagrams/set-l35.mjs';

const out = join(dirname(fileURLToPath(import.meta.url)), '..', 'assets', 'diagrams');
await mkdir(out, { recursive: true });
const all = { ...setA, ...setB, ...setC, ...setL26, ...setL27, ...setL28, ...setL29, ...setL30, ...setL31, ...setL32, ...setL33, ...setL34, ...setL35 };
for (const make of Object.values(all)) {
  const svg = make();
  const file = svg.match(/data-name="([\w-]+)"/)[1];
  await writeFile(join(out, `${file}.svg`), svg);
  console.log(`  ✓ ${file}.svg  ${(svg.length / 1024).toFixed(1)} KB`);
}
if (warnings.length) {
  console.log(`\n${warnings.length} possible text overflow(s):`);
  for (const w of warnings) console.log(`  ! ${w}`);
}
