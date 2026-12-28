// Binary frames on the board's WebSocket: kind (1 byte) + stream id (uint32
// big endian) + payload.
export const KIND_BODY = 1;
export const KIND_TEXT = 2;
export const KIND_BINARY = 3;
export type FrameKind = typeof KIND_BODY | typeof KIND_TEXT | typeof KIND_BINARY;

export function frame(kind: FrameKind, id: number, payload: ArrayBuffer | Uint8Array): Uint8Array {
  const body = payload instanceof Uint8Array ? payload : new Uint8Array(payload);
  const out = new Uint8Array(5 + body.byteLength);
  out[0] = kind;
  new DataView(out.buffer).setUint32(1, id);
  out.set(body, 5);
  return out;
}

export interface Frame {
  kind: number;
  id: number;
  payload: Uint8Array;
}

// null for a message too short to be a frame.
export function parseFrame(message: ArrayBuffer): Frame | null {
  const bytes = new Uint8Array(message);
  if (bytes.byteLength < 5) return null;
  return {
    kind: bytes[0] as number,
    id: new DataView(bytes.buffer, bytes.byteOffset, bytes.byteLength).getUint32(1),
    payload: bytes.slice(5),
  };
}
