const { createCanvas } = require('@napi-rs/canvas');

const palettes = [
  { shadow: [183, 137, 151], light: [251, 224, 232] },
  { shadow: [202, 74, 116], light: [251, 186, 205] },
  { shadow: [222, 30, 105], light: [255, 191, 229] }
];

const clamp = x => Math.min(1, Math.max(0, x));
function smoothstep(start, end, value) {
  const t = clamp((value - start) / (end - start));
  return t * t * (3 - 2 * t);
}

function edgeSamples(size) {
  const levels = [[], [], []];
  for (let y = 0; y < size; y++) {
    for (let x = 0; x < size; x++) {
      const toSide = Math.min(x + .5, size - x - .5);
      const toTop = y + .5;
      const toBottom = size - y - .5;
      const nearest = Math.min(toSide, toTop, toBottom);
      const depth = nearest / size;
      if (depth >= .105) continue;
      const u = (x + .5) / size, v = (y + .5) / size;
      const distanceAlongEdge = nearest === toBottom ? Math.abs(u - .5)
        : nearest === toTop ? 1.5 + Math.min(u, 1 - u) : 1.5 - v;
      const core = Math.exp(-(((depth - .003) / .0062) ** 2));
      const texture = .955 + .03 * Math.sin((u + v) * 67) + .015 * Math.sin((u - v) * 105);
      const edge = texture * (.72 * core + .63 * Math.exp(-((depth / .015) ** 2)) + .24 * Math.exp(-depth / .014));
      const offset = 4 * (y * size + x);
      if (depth <= .036) {
        const masks = [clamp((.271 - distanceAlongEdge) / .045), clamp((1.027 - distanceAlongEdge) / .045)];
        if (masks[0] > 0) {
          const chalkCore = Math.exp(-(((depth - .0035) / .0080) ** 2));
          const chalkEdge = texture * (.72 * chalkCore + .64 * Math.exp(-((depth / .0165) ** 2)) + .24 * Math.exp(-depth / .014));
          levels[0].push({ offset, core: chalkCore, edge: chalkEdge * masks[0], haze: 0 });
        }
        if (masks[1] > 0) levels[1].push({ offset, core, edge: edge * masks[1], haze: 0 });
      }
      // Let the bright rim itself keep the previous colour and brightness.
      const haze = Math.exp(-((depth / .048) ** 2)) * smoothstep(.006, .015, depth)
        * (1 - smoothstep(.075, .105, depth));
      levels[2].push({ offset, core, edge, haze });
    }
  }
  return levels;
}

module.exports = function makeBond(size) {
  return edgeSamples(size).map((samples, rank) => {
    const canvas = createCanvas(size, size);
    const ctx = canvas.getContext('2d');
    const pixels = ctx.createImageData(size, size);
    const { shadow, light } = palettes[rank];
    const delta = light.map((value, channel) => value - shadow[channel]);
    return {
      canvas,
      draw(seconds) {
        const t = seconds % 6.4;
        const beat = Math.exp(-(((t - 1.38) / .16) ** 2) / 2) + .68 * Math.exp(-(((t - 1.82) / .19) ** 2) / 2);
        const lift = [.04 * (1 + Math.sin(t * Math.PI / 3.2)), .085 * (1 - Math.cos(t * Math.PI / 1.6)), .48 * beat][rank];
        const exposure = [.80, .85, .94][rank] + lift;
        const highlight = [.61, .53, .59][rank] + lift * .70;
        const hazeStrength = .36 + .18 * beat;
        const rgba = pixels.data;
        for (const p of samples) {
          const sheen = Math.min(1, p.core * highlight);
          const alpha = clamp(p.edge * exposure);
          const i = p.offset;
          rgba[i] = Math.round(shadow[0] + delta[0] * sheen);
          rgba[i + 1] = Math.round(shadow[1] + delta[1] * sheen);
          rgba[i + 2] = Math.round(shadow[2] + delta[2] * sheen);
          rgba[i + 3] = Math.round(255 * (alpha + (1 - alpha) * p.haze * hazeStrength));
        }
        ctx.putImageData(pixels, 0, 0);
      }
    };
  });
};

