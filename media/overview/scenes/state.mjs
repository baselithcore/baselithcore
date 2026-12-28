import { G, W, M, code, type, box, layer, dot, rule, enter, title, lin, ease, smooth } from '../stage/ink.mjs';
import { caption, veil, top, beam, field, route } from '../stage/optics.mjs';
import { shoot, project } from '../stage/space.mjs';
import { vault, plates } from '../stage/network.mjs';

export function memory(t) {
  shoot(vault, t);
  veil(1020);
  top('TIERED MEMORY');
  title(t, ['Keep what', 'matters.'], 98, 337, 128, W, 672);
  ['Short-term', 'Mid-term', 'Long-term'].forEach((label, i) => {
    const [x, y] = project(plates[i]);
    const yy = 300 + 226 * i;
    const on = t >= [0.18, 1.42, 2.25][i];
    enter(t, 0.14 * i, () => {
      type(label, 991, yy, 49, on ? W : M, 510, 267, 'right');
      rule(1013, yy - 15, x - 229, y, on ? G : M, 2);
      dot(x - 229, y, 6, on ? G : M);
    });
  });
  if (t < 3.19) {
    enter(t, 0.47, () => type('“Leave parcels', 109, 672, 76, W, 490, 698));
    enter(t, 0.65, () => type('at the door.”', 109, 763, 76, G, 490, 707));
  } else {
    enter(t, 3.18, () => code('recall("delivery")', 108, 634, 55, G, 657));
    enter(t, 3.64, () => {
      type('Leave it at the door.', 109, 756, 65, W, 520, 673);
      type('Do not call.', 109, 835, 65, W);
    });
  }
}
export function search(t) {
  field(t);
  top('HYBRID SEARCH');
  title(t, ['How long do I have', 'to return it?'], 105, 358, 111, W, 933);
  enter(t, 1.15, () => type('30 days', 94, 772, 212, G, 580, 882));
  for (let i = 2; i >= 0; i--) {
    const k = ease(t, 0.06 + i * 0.14, 0.83);
    layer(
      () => {
        const x = 1110 + i * 43,
          y = 181 - i * 43;
        box(x, y, 595, 678, i ? '#17232d' : '#111b24');
        rule(x, y, x + 595, y, i ? '#617586' : G, 3);
        if (i) return;
        code('returns-policy', x + 35, y + 90, 50, W, 522);
        for (let j = 0; j < 8; j++) box(x + 38, y + 157 + j * 58, 510 - (j % 3) * 46, 11, '#34424e');
        box(x + 20, y + 270, 555, 177, '#111b24');
        ['Items can be returned', 'within 30 days of delivery.'].forEach((s, j) => {
          const top = y + 278 + j * 83;
          box(x + 29, top, 539, 76, '#214b41');
          type(s, x + 38, top + 54, 51, W, 520, 510);
        });
        beam(x + 295, y + 110 + 394 * lin(t, 0.64, 1.27), 443, G, 1 - smooth(t, 1.77, 0.25));
      },
      124 * (1 - k),
      0,
      0,
      1,
      k
    );
  }
  enter(t, 2.14, () => {
    code('[returns-policy]', 114, 878, 53, G);
    route(1106, 612, 647, 857, smooth(t, 2.14, 0.42));
  });
}
export function storage(t, compact = false) {
  const split = compact ? 2.59 : 3.15;
  if (t < split) {
    shoot(vault, t, { store: true, x: 1422, r: 17.2, az: 0.73 - t * 0.27, tilt: 0.46 });
    veil(1243);
    top('STORAGE');
    caption(t, 'A tier for each job.', 101, 285, 995, W, 109);
    [
      ['Tier 0', 'Graph', 'FalkorDB'],
      ['Tier 1', 'Cache', 'Redis'],
      ['Tier 2', 'Queue', 'Redis'],
      ['', 'Vectors', 'Qdrant or pgvector'],
      ['', 'Records', 'PostgreSQL'],
    ].forEach(([id, label, engine], i) => {
      const y = 433 + 107 * i;
      enter(
        t,
        0.12 + i * (compact ? 0.1 : 0.24),
        () => {
          rule(110, y - 75, 1024, y - 75, '#36454b');
          code(id, 112, y, 42, G);
          type(label, 322, y, 54, W, 510, 233);
          code(engine, 1010, y, 44, i < 3 ? W : M, 425, 'right');
        },
        26
      );
    });
  } else {
    const u = t - split;
    field(u);
    top('TENANT ISOLATION');
    caption(u, 'Same query. Separate data.', 103, 275, 1668, W, 119);
    code('recall("delivery")', 960, 450, 62, G, 799, 'center');
    ['acme', 'globex'].forEach((name, i) => {
      const x = 438 + i * 1044;
      route(960, 511, x, 632, smooth(u, 0.28, 0.66), i ? '#92abc9' : G, 4);
      code(name, x, 720, 54, M, 400, 'center');
      enter(u, (compact ? 0.42 : 0.73) + i * 0.21, () =>
        type(i ? 'No results' : 'Leave it at the door.', x, 841, 79, i ? W : G, 560, 794, 'center')
      );
    });
  }
}
