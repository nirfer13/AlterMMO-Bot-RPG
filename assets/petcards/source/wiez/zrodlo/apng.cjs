const { PNG } = require('pngjs');

const signature = Buffer.from('89504e470d0a1a0a', 'hex');
const crcTable = Uint32Array.from({ length: 256 }, (_, byte) => {
  let value = byte;
  for (let bit = 0; bit < 8; bit++) {
    value = (value >>> 1) ^ ((value & 1) ? 0xedb88320 : 0);
  }
  return value >>> 0;
});

function chunk(tag, data) {
  const output = Buffer.alloc(12 + data.length);
  output.writeUInt32BE(data.length, 0);
  output.write(tag, 4, 'ascii');
  data.copy(output, 8);
  let crc = 0xffffffff;
  for (let i = 4; i < output.length - 4; i++) {
    crc = (crc >>> 8) ^ crcTable[(crc ^ output[i]) & 255];
  }
  output.writeUInt32BE((crc ^ 0xffffffff) >>> 0, output.length - 4);
  return output;
}

function changedArea(current, previous, side) {
  if (!previous) return { x: 0, y: 0, width: side, height: side };
  const a = new Uint32Array(current.buffer, current.byteOffset, current.length / 4);
  const b = new Uint32Array(previous.buffer, previous.byteOffset, previous.length / 4);
  let x0 = side, x1 = -1, y0 = side, y1 = -1;
  for (let y = 0; y < side; y++) {
    for (let x = 0; x < side; x++) {
      const i = y * side + x;
      if (a[i] === b[i]) continue;
      if (x < x0) x0 = x;
      if (x > x1) x1 = x;
      if (y < y0) y0 = y;
      y1 = y;
    }
  }
  // A one-pixel copy represents a held frame with its own 50 ms duration.
  if (x1 < 0) return { x: 0, y: 0, width: 1, height: 1 };
  return { x: x0, y: y0, width: x1 - x0 + 1, height: y1 - y0 + 1 };
}

function compressedPixels(current, side, rect) {
  const widthBytes = rect.width * 4;
  let data = current;
  if (rect.width !== side || rect.height !== side) {
    data = Buffer.alloc(widthBytes * rect.height);
    for (let row = 0; row < rect.height; row++) {
      const start = ((rect.y + row) * side + rect.x) * 4;
      current.copy(data, row * widthBytes, start, start + widthBytes);
    }
  }
  const png = PNG.sync.write({ width: rect.width, height: rect.height, data },
    { colorType: 6, inputColorType: 6, inputHasAlpha: true, deflateLevel: 9 });
  const dataChunks = [];
  for (let at = 8; at < png.length;) {
    const length = png.readUInt32BE(at);
    if (png.toString('ascii', at + 4, at + 8) === 'IDAT') {
      dataChunks.push(png.subarray(at + 8, at + 8 + length));
    }
    at += 12 + length;
  }
  return Buffer.concat(dataChunks);
}

function encodeAnimation(layer, settings) {
  const side = settings.animation_size[0];
  const header = Buffer.alloc(13);
  header.writeUInt32BE(side, 0);
  header.writeUInt32BE(side, 4);
  header[8] = 8; // 8 bits per channel
  header[9] = 6; // RGBA
  const animation = Buffer.alloc(8);
  animation.writeUInt32BE(settings.frame_count, 0);
  animation.writeUInt32BE(settings.loop_count, 4);
  const parts = [signature, chunk('IHDR', header), chunk('acTL', animation)];
  const ctx = layer.canvas.getContext('2d');
  let previous, sequence = 0;
  for (let index = 0; index < settings.frame_count; index++) {
    layer.draw(index * settings.frame_duration_ms / 1000);
    const rgba = ctx.getImageData(0, 0, side, side).data;
    const current = Buffer.from(rgba.buffer, rgba.byteOffset, rgba.byteLength);
    const rect = changedArea(current, previous, side);
    const info = Buffer.alloc(26);
    info.writeUInt32BE(sequence++, 0);
    info.writeUInt32BE(rect.width, 4);
    info.writeUInt32BE(rect.height, 8);
    info.writeUInt32BE(rect.x, 12);
    info.writeUInt32BE(rect.y, 16);
    info.writeUInt16BE(settings.frame_duration_ms, 20);
    info.writeUInt16BE(1000, 22);
    // dispose=NONE and blend=SOURCE copy straight RGBA without re-blending alpha.
    parts.push(chunk('fcTL', info));
    const pixels = compressedPixels(current, side, rect);
    if (index === 0) {
      parts.push(chunk('IDAT', pixels));
    } else {
      const prefix = Buffer.alloc(4);
      prefix.writeUInt32BE(sequence++, 0);
      parts.push(chunk('fdAT', Buffer.concat([prefix, pixels])));
    }
    previous = current;
  }
  parts.push(chunk('IEND', Buffer.alloc(0)));
  return Buffer.concat(parts);
}

module.exports = encodeAnimation;
