// Shared timeline. All action and sound cues use seconds relative to the shot.
const SCENES = {
  stack: {
    length: 4,
    title: 'A self-hosted runtime',
    cues: [
      [0.12, 'slab'],
      [0.95, 'slab'],
      [2.5, 'soft'],
    ],
  },
  extensions: {
    length: 5,
    title: 'Signed plugins and reversible updates',
    cues: [
      [0.3, 'type'],
      [2.4, 'dock'],
      [3.52, 'deny'],
    ],
  },
  checklist: {
    length: 4,
    title: 'Load and validate skills',
    cues: [
      [0.3, 'step'],
      [1.52, 'deny'],
      [2.8, 'open'],
    ],
  },
  dispatch: {
    length: 5,
    title: 'Crews and task auctions',
    cues: [
      [0.2, 'step'],
      [0.52, 'step'],
      [0.85, 'step'],
      [2.36, 'soft'],
      [3.68, 'land'],
    ],
  },
  forecast: {
    length: 6,
    title: 'Twenty-plus patterns and a world model',
    cues: [
      [0.28, 'soft'],
      [1.22, 'step'],
      [2.75, 'slab'],
      [3.77, 'step'],
      [4.64, 'land'],
    ],
  },
  stall: {
    length: 4,
    title: 'A verifier stops repeated failures',
    cues: [
      [0.32, 'gate'],
      [0.98, 'gate'],
      [1.65, 'gate'],
      [2.24, 'stop'],
    ],
  },
  isolation: {
    length: 5,
    title: 'Storage tiers and separate tenants',
    cues: [
      [0.19, 'key'],
      [0.48, 'key'],
      [0.75, 'key'],
      [2.7, 'slab'],
      [3.6, 'soft'],
    ],
  },
  spend: {
    length: 6,
    title: 'Route by task and limit cost',
    cues: [
      [0.4, 'step'],
      [1.39, 'step'],
      [2.65, 'coin'],
      [3, 'coin'],
      [3.25, 'coin'],
      [3.46, 'coin'],
      [3.64, 'coin'],
      [3.83, 'coin'],
      [4, 'coin'],
      [4.16, 'coin'],
      [4.5, 'stop'],
    ],
  },
  steer: {
    length: 5,
    title: 'Correct a run and approve the refund',
    cues: [
      [0.32, 'type'],
      [2.15, 'gate'],
      [3.47, 'press'],
      [3.62, 'open'],
    ],
  },
  monitor: {
    length: 4,
    title: 'Trace costs and watch quality',
    cues: [
      [0.34, 'step'],
      [1.15, 'coin'],
      [1.9, 'slab'],
      [2.88, 'deny'],
    ],
  },
  exposure: {
    length: 6,
    title: 'A rollout with a 100-user limit',
    cues: [
      [0.1, 'hit'],
      [1.45, 'gate'],
      [3.15, 'soft'],
    ],
  },
  auction: {
    length: 8,
    title: 'Swarm chooses a release agent',
    cues: [
      [0.2, 'slab'],
      [0.47, 'slab'],
      [0.74, 'slab'],
      [2, 'step'],
      [2.5, 'step'],
      [3, 'step'],
      [4.4, 'land'],
    ],
  },
  simulate: {
    length: 6,
    title: 'World model simulates the rollout',
    cues: [
      [0.3, 'gate'],
      [1.35, 'burst'],
      [3.2, 'deny'],
    ],
  },
  verify: {
    length: 8,
    title: 'A verifier stops repeated failures',
    cues: [
      [0.6, 'gate'],
      [2, 'gate'],
      [3.4, 'gate'],
      [4.6, 'stop'],
    ],
  },
  branch: {
    length: 8,
    title: 'Fork the checkpoint for a pilot',
    cues: [
      [0.2, 'rewind'],
      [1.5, 'wake'],
      [3.8, 'slab'],
      [5.3, 'land'],
    ],
  },
  skill: {
    length: 10,
    title: 'Test revisions of a rollout checklist',
    cues: [
      [0.35, 'type'],
      [1.7, 'step'],
      [3.5, 'deny'],
      [6.5, 'open'],
    ],
  },
  rerun: {
    length: 6,
    title: 'Change one input and run again',
    cues: [
      [0.35, 'type'],
      [2, 'gate'],
      [3.55, 'deny'],
    ],
  },
  tryRelease: {
    length: 6,
    title: 'Run release_demo.py',
    cues: [
      [0.38, 'land'],
      [1.6, 'type'],
    ],
  },
  hook: {
    length: 5,
    title: 'The customer paid twice',
    cues: [
      [0.5, 'step'],
      [1, 'pay'],
      [1.25, 'crash'],
      [2.5, 'step'],
      [3, 'pay2'],
      [3.75, 'step'],
    ],
  },
  reveal: {
    length: 4,
    title: 'BaselithCore',
    cues: [
      [0.2, 'slab'],
      [0.35, 'slab'],
      [0.5, 'slab'],
      [1.8, 'land'],
    ],
  },
  architecture: {
    length: 7,
    title: 'Your plugins, one core',
    cues: [
      [0.05, 'slab'],
      [0.95, 'soft'],
      [3.75, 'gate'],
      [4.35, 'step'],
      [5.15, 'land'],
      [6.6, 'gate'],
    ],
  },
  plugin: {
    length: 9,
    title: 'A domain as a signed plugin',
    cues: [
      [0.2, 'type'],
      [0.85, 'dock'],
      [1.25, 'step'],
      [1.55, 'step'],
      [1.85, 'step'],
      [2.15, 'step'],
      [2.45, 'step'],
      [2.75, 'step'],
      [3.8, 'soft'],
      [4.8, 'gate'],
      [5.45, 'deny'],
      [7.35, 'dock'],
    ],
  },
  protocols: {
    length: 5,
    title: 'MCP and A2A are built in',
    cues: [
      [0.92, 'step'],
      [1.49, 'soft'],
      [2.32, 'step'],
      [2.89, 'soft'],
      [3.35, 'land'],
    ],
  },
  workflow: {
    length: 4,
    title: 'One workflow, four ways in',
    cues: [
      [0.5, 'step'],
      [1, 'step'],
      [1.5, 'step'],
      [2, 'step'],
      [2.75, 'land'],
    ],
  },
  patterns: {
    length: 8,
    title: 'More than 20 agentic patterns',
    cues: [
      [0.1, 'key'],
      [0.23, 'key'],
      [0.36, 'key'],
      [0.49, 'key'],
      [0.62, 'key'],
      [0.75, 'key'],
      [0.88, 'key'],
      [1.01, 'key'],
      [3.9, 'soft'],
      [4.5, 'step'],
      [5.45, 'step'],
      [6.3, 'land'],
    ],
  },
  team: {
    length: 5,
    title: 'A team in a few lines',
    cues: [
      [0.15, 'key'],
      [0.41, 'key'],
      [0.54, 'key'],
      [0.8, 'key'],
      [0.93, 'key'],
      [1.06, 'key'],
      [1.19, 'key'],
      [1.32, 'key'],
      [1.85, 'step'],
      [2.85, 'step'],
      [3.85, 'land'],
    ],
  },
  memory: {
    length: 5,
    title: 'Memory in three tiers',
    cues: [
      [0.22, 'key'],
      [0.37, 'key'],
      [0.52, 'key'],
      [0.67, 'key'],
      [0.82, 'key'],
      [1.32, 'key'],
      [1.87, 'key'],
      [2.22, 'key'],
      [1.55, 'step'],
      [2.3, 'dock'],
      [3.4, 'land'],
    ],
  },
  search: {
    length: 4,
    title: 'Answers cite their source',
    cues: [
      [0.05, 'type'],
      [0.75, 'soft'],
      [1.45, 'step'],
      [2.45, 'dock'],
    ],
  },
  storage: {
    length: 6,
    title: 'Storage tiers and tenants',
    cues: [
      [0.35, 'step'],
      [0.67, 'step'],
      [0.99, 'step'],
      [1.31, 'step'],
      [1.63, 'step'],
      [3.2, 'slab'],
      [3.9, 'soft'],
    ],
  },
  crash: {
    length: 7,
    title: 'Crash mid-run, charge once',
    cues: [
      [0.75, 'step'],
      [1.25, 'pay'],
      [2, 'crash'],
      [3.5, 'wake'],
      [4.75, 'land'],
      [5.25, 'soft'],
    ],
  },
  fork: {
    length: 4,
    title: 'Rewind a run and fork it',
    cues: [
      [0.6, 'rewind'],
      [1.4, 'soft'],
      [2.2, 'land'],
    ],
  },
  models: {
    length: 4,
    title: 'The model goes down, the run goes on',
    cues: [
      [0.85, 'deny'],
      [1.5, 'wake'],
      [1.95, 'land'],
    ],
  },
  budget: {
    length: 4,
    title: 'The budget stops the run',
    cues: [
      [0.35, 'coin'],
      [0.65, 'coin'],
      [0.9, 'coin'],
      [1.1, 'coin'],
      [1.3, 'coin'],
      [1.48, 'coin'],
      [1.65, 'coin'],
      [1.8, 'coin'],
      [2.1, 'stop'],
    ],
  },
  approval: {
    length: 5,
    title: 'Risky actions wait for you',
    cues: [
      [0.75, 'gate'],
      [2.9, 'press'],
      [3, 'open'],
      [3.55, 'land'],
    ],
  },
  mandate: {
    length: 4,
    title: 'A signed spending limit',
    cues: [
      [0.1, 'land'],
      [1.35, 'deny'],
    ],
  },
  injection: {
    length: 4,
    title: 'Tool output is only data',
    cues: [
      [0.1, 'soft'],
      [1.25, 'gate'],
      [2.1, 'deny'],
    ],
  },
  evidence: {
    length: 6,
    title: 'An audit trail and legal deadlines',
    cues: [
      [0, 'key'],
      [0.03, 'key'],
      [0.11, 'key'],
      [0.19, 'key'],
      [0.95, 'gate'],
      [1.6, 'deny'],
      [3, 'step'],
      [3.14, 'step'],
      [3.28, 'step'],
      [3.42, 'step'],
      [3.8, 'soft'],
    ],
  },
  trace: {
    length: 4,
    title: 'Every step traced, with its cost',
    cues: [
      [0.35988, 'key'],
      [0.75523, 'key'],
      [0.91584, 'key'],
      [1.22718, 'key'],
      [1.74608, 'key'],
      [0.66381, 'coin'],
      [1.21977, 'coin'],
      [2.05, 'coin'],
      [2.2, 'land'],
    ],
  },
  promote: {
    length: 4,
    title: 'A real run becomes a test',
    cues: [
      [0.75, 'dock'],
      [2, 'land'],
      [2.8, 'deny'],
    ],
  },
  proof: { length: 3, title: 'More than 23,000 tests', cues: [[0, 'burst']] },
  invite: {
    length: 5,
    title: 'Try it today',
    cues: [
      [0.5, 'land'],
      [1.15, 'type'],
      [1.9, 'soft'],
    ],
  },
};
// The approved mix contains transition sounds at these boundaries.
const CUT_AFTER = new Set(['hook', 'reveal', 'crash>fork', 'trace>proof', 'promote>proof', 'proof']);
const VERSIONS = {
  release: ['exposure', 'auction', 'simulate', 'verify', 'branch', 'skill', 'rerun', 'tryRelease'],
  short: [
    'hook',
    'reveal',
    'stack',
    'extensions',
    'checklist',
    'protocols',
    'dispatch',
    'forecast',
    'stall',
    'memory',
    'search',
    'isolation',
    'crash',
    'spend',
    'steer',
    'injection',
    'monitor',
    'proof',
    'invite',
  ],
  long: [
    'hook',
    'reveal',
    'architecture',
    'plugin',
    'protocols',
    'workflow',
    'patterns',
    'team',
    'memory',
    'search',
    'storage',
    'crash',
    'fork',
    'models',
    'budget',
    'approval',
    'mandate',
    'injection',
    'evidence',
    'trace',
    'promote',
    'proof',
    'invite',
  ],
};
export const cut =
  globalThis.process?.env.CUT || new URLSearchParams(globalThis.location?.search).get('cut') || 'short';
if (!VERSIONS[cut]) throw Error(`CUT is ${Object.keys(VERSIONS).join(' or ')}, not ${cut}`);

let clock = 0;
export const shots = VERSIONS[cut].map((name, i, all) => {
  const before = all[i - 1];
  const travel = i > 0 && !CUT_AFTER.has(before) && !CUT_AFTER.has(`${before}>${name}`);
  const shot = { name, travel, start: clock, ...SCENES[name] };
  clock += shot.length;
  return shot;
});
export const duration = clock;

/** Sounds, in film time. `node cues.mjs` hands them to the score. */
export const cues = shots.flatMap(({ start, cues }) =>
  cues.map(([at, name]) => [Number((start + at).toFixed(3)), name])
);
