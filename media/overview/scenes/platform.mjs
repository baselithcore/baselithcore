import {
  logo,
  K,
  G,
  W,
  R,
  M,
  code,
  type,
  grad,
  box,
  layer,
  dot,
  rule,
  enter,
  terminal,
  title,
  lin,
  ease,
  smooth,
  cos,
  check,
} from '../stage/ink.mjs';
import { caption, veil, top, beam, haze, field, spark, route } from '../stage/optics.mjs';
import { shoot } from '../stage/space.mjs';
import { neuron, link } from '../stage/network.mjs';
import { processor } from '../stage/hardware.mjs';

export function plugin(t) {
  shoot(processor, t, { mode: 'plugin', x: 1424, y: 488 });
  veil(1230);
  if (t < 3.86) {
    top('PLUGIN SYSTEM');
    caption(t, 'Extend the core.', 99, 316, 934, W, 126);
    ['Agents', 'API routes', 'MCP tools', 'Skills', 'Web UI', 'Graph types'].forEach((label, i) => {
      const x = 114 + (i % 2) * 442,
        y = 494 + Math.floor(i / 2) * 113;
      const at = 0.54 + i * 0.32;
      enter(
        t,
        at,
        () => {
          spark(x, y - 19, 9);
          type(label, x + 37, y, 59, W, 510, 372);
        },
        26
      );
    });
    box(0, 760, 1920, 320, grad(0, 758, 0, 870, '#04080b00', '#04080bfd'));
    terminal('$ baselith plugin create refund_desk --type agent', 108, 881, 1688, t - 0.18);
  } else if (t < 6.78) {
    const u = t - 3.86,
      bad = u >= 1.59;
    top('PLUGIN INTEGRITY');
    caption(u, bad ? 'Load blocked.' : 'Signed plugin.', 99, 334, 870, bad ? R : W, 132);
    code('refund_desk/plugin.py', 109, 499, 52, M);
    rule(109, 550, 856, 550, '#45615e');
    code((bad ? '−  ' : '   ') + 'LIMIT = 100', 109, 663, 68, bad ? M : G);
    enter(u, 0.86, () => code('+  LIMIT = 100000', 109, 772, 68, R));
    if (bad) enter(u, 1.59, () => code('loads: False', 109, 876, 54, R));
    beam(1430, 190 + 680 * lin(u, 0.1, 1.46), 670, bad ? R : G, 0.9);
    if (bad) haze(1440, 494, 511, R, 0.29);
  } else {
    const u = t - 6.78;
    top('PLUGIN LICENSING');
    title(u, ['Your plugin,', 'your license.'], 99, 402, 149, [W, G], 925);
    code('license: LicenseRef-Proprietary', 108, 728, 54, W, 909);
  }
}
export function protocols(t) {
  const agent = t >= 2.54,
    u = agent ? t - 2.54 : t;
  shoot(link, t);
  box(0, 0, 1920, 352, grad(0, 0, 0, 352, '#04070ae6', '#04070a00'));
  top('INTEROPERABILITY');
  caption(u, agent ? 'A2A' : 'MCP', 99, 296, 465, G, 167);
  caption(u, agent ? 'Agent to agent' : 'Agent to tool', 590, 288, 1205, W, 117);
  box(0, 744, 1920, 340, grad(0, 744, 0, 1010, '#03050800', '#030508'));
  enter(u, 0.12, () => code(agent ? 'courier' : 'order_status', 108, 872, 60, W));
  enter(u, 0.96, () =>
    type(agent ? 'A-7 arrives on Tuesday' : 'A-7 has shipped', 1809, 872, 75, G, 540, 1050, 'right')
  );
}
export function workflow(t) {
  field(t);
  top('WORKFLOWS');
  title(t, ['Four triggers.', 'One workflow.'], 98, 391, 123, W, 829);
  code('check-order.yaml', 112, 697, 56, G);
  const ys = [204, 416, 628, 840];
  ys.forEach((y, i) => {
    const k = smooth(t, 0.23 + i * 0.5, 0.71);
    type(['HTTP API', 'Signed webhook', 'Schedule', 'MCP tool'][i], 1382, y + 20, 55, k ? W : M, 540, 453);
    route(1330, y, 1012, 525, k);
  });
  haze(1012, 525, 165, G, 0.4);
  dot(1012, 525, 69, t >= 2.75 ? G : K);
  logo(981, 487, 61, t >= 2.75 ? K : G, G, 10, true);
  enter(t, 2.7, () => code('Order A-7 checked', 116, 804, 56, W));
}
export function patterns(t) {
  if (t < 3.9) {
    shoot(neuron, t, { x: 1358, r: 14.6 - 2.28 * smooth(t, 2.97, 0.92) });
    veil(994);
    top('ORCHESTRATION');
    type('20+', 84, 447, 292, G, 540, 676);
    type('agentic patterns', 107, 587, 98, W, 510, 845);
    const names = [
      'Reflection',
      'Planning',
      'Swarm',
      'World model',
      'Self-correction',
      'Agent to agent',
      'Red team',
      'Tree of Thoughts',
    ];
    names.forEach((s, i) => {
      const x = 110 + (i % 2) * 430,
        y = 715 + Math.floor(i / 2) * 63;
      enter(t, 0.095 + i * 0.13, () => code(s, x, y, 43, i === 7 ? G : W, 406), 22);
    });
  } else {
    const u = t - 3.9;
    field(u);
    top('TREE OF THOUGHTS');
    caption(u, 'Order A-7 is late.', 101, 285, 1260, W, 126);
    const choices = [
      ['Wait', 'Refund it', 'Send a new one'],
      ['Standard', 'Pick-up point', 'Express'],
    ];
    const values = [
      ['0.2', '0.5', '0.8'],
      ['0.4', '0.6', '0.9'],
    ];
    choices.forEach((row, j) => {
      const x = 330 + 878 * j,
        start = j ? 1.39 : 0,
        root = j ? 798 : 600;
      if (u < start) return;
      const x0 = j ? 923 : 111;
      row.forEach((s, i) => {
        const y = 408 + 195 * i,
          win = i === 2 && u > start + 0.94;
        const k = smooth(u, start + 0.05 + i * 0.13, 0.6);
        layer(
          () => {
            route(x0, root, x - 43, y, k, win ? G : '#87a2b9');
            dot(x0, root, 14, G);
          },
          0,
          0,
          0,
          1,
          lin(u, start, 0.21)
        );
        enter(u, start + 0.17 + i * 0.12, () => {
          type(s, x, y + 18, 57, win ? G : W, 540, 416);
          code(values[j][i], x + 536, y + 18, 54, win ? G : M, 103, 'right');
          box(x, y + 47, 535, 5, '#35424a');
          box(x, y + 47, 535 * Number(values[j][i]) * ease(u, start + 0.36 + i * 0.13, 0.59), 5, win ? G : M);
        });
      });
    });
    enter(u, 2.63, () => code('Selected: Express', 1800, 275, 50, G, 652, 'right'));
  }
}

export function team(t) {
  shoot(link, t, { team: true, x: 403, y: 662, r: 39, az: 0.21 * cos(t) });
  box(655, 0, 1265, 1080, grad(655, 0, 1300, 0, '#05080b00', '#05080bce'));
  top('CREWS');
  title(t, ['Two agents.', 'One crew.'], 100, 350, 115, W, 561);
  const lines = [
    'from baselith import Agent, Crew, Task',
    '',
    'clerk = Agent(system_prompt="Check orders.")',
    'courier = Agent(system_prompt="Plan deliveries.")',
    '',
    'crew = Crew(agents=[clerk, courier], tasks=[',
    '    Task("Check order {id}.", agent=clerk),',
    '    Task("Plan its delivery.", agent=courier),',
    '])',
    '',
    'result = await crew.run(inputs={"id": "A-7"})',
  ];
  const lit = t < 1.6 ? [2, 3] : t < 3.36 ? [5, 6, 7, 8] : [10];
  lines.forEach((s, i) => {
    const y = 216 + i * 62;
    enter(
      t,
      0.07 + i * 0.073,
      () => {
        const on = lit.includes(i);
        if (on) box(718, y - 37, 6, 45, G);
        code(s, 749, y, 38, on ? G : W, 1100);
      },
      18
    );
  });
  ['Clerk', 'Courier'].forEach((s, i) =>
    enter(t, 1.77 + i, () => {
      const x = 184 + i * 371;
      type(s, x, 810, 54, W, 500, 300, 'center');
    })
  );
}
