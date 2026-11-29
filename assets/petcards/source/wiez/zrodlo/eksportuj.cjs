const fs = require('node:fs');
const path = require('node:path');
const makeBond = require('./wiez.cjs');
const encodeAnimation = require('./apng.cjs');
const config = require('../wiez.json');

const destination = path.resolve(__dirname, '..', 'nakladki');
const tiers = config.levels.filter(tier => tier.level > 0);
const settings = config.render;

function writeStills(staging) {
  const layers = makeBond(settings.static_size[0]);
  for (const tier of tiers) {
    const effect = layers[tier.level - 1];
    effect.draw(settings.static_sample_ms / 1000);
    fs.writeFileSync(path.join(staging, path.basename(tier.static_png)), effect.canvas.toBuffer('image/png'));
  }
}

function exportAll() {
  fs.mkdirSync(destination, { recursive: true });
  const staging = fs.mkdtempSync(path.join(destination, '.eksport-'));
  try {
    writeStills(staging);
    const layers = makeBond(settings.animation_size[0]);
    for (const tier of tiers) {
      const name = path.basename(tier.animated_apng);
      fs.writeFileSync(path.join(staging, name), encodeAnimation(layers[tier.level - 1], settings));
      console.log(name);
    }
    for (const name of fs.readdirSync(staging)) {
      fs.renameSync(path.join(staging, name), path.join(destination, name));
    }
  } finally {
    for (const tier of tiers) {
      for (const file of [tier.static_png, tier.animated_apng]) {
        fs.rmSync(path.join(staging, path.basename(file)), { force: true });
      }
    }
    fs.rmdirSync(staging);
  }
}

try { exportAll(); }
catch (error) { console.error(error.message); process.exitCode = 1; }

