// Supervisor 事件流 WS 分片重组。
// 服务端 send_ws_json 把 UTF-8 超过 60 KiB 的事件切成 32 KiB 的 event_chunk（data 为 base64），
// 同一连接上的分片按 index 顺序连续到达；这里收齐后拼接解码出原事件。任何不连续、
// 超限或解码失败都丢弃当前分片组（只会在连接异常时发生），该事件靠重连后的按 seq 补发找回。

export const WS_EVENT_MAX_BYTES = 8 * 1024 * 1024;

export interface EventChunkFrame {
  type: 'event_chunk';
  id: string;
  index: number;
  count: number;
  bytes: number;
  data: string;
}

function decodeBase64(data: string): Uint8Array {
  const binary = atob(data);
  const out = new Uint8Array(binary.length);
  for (let i = 0; i < binary.length; i += 1) out[i] = binary.charCodeAt(i);
  return out;
}

export class EventChunkAssembler {
  private id = '';
  private parts: Uint8Array[] = [];
  private size = 0;

  private reset(id = ''): void {
    this.id = id;
    this.parts = [];
    this.size = 0;
  }

  /** 加入一段分片；收齐时返回重组后的事件对象，否则返回 null。 */
  add(frame: EventChunkFrame): unknown | null {
    if (frame.index === 0) this.reset(frame.id);
    if (frame.id !== this.id || frame.index !== this.parts.length || frame.bytes > WS_EVENT_MAX_BYTES) {
      this.reset();
      return null;
    }
    let part: Uint8Array;
    try {
      part = decodeBase64(frame.data);
    } catch {
      this.reset();
      return null;
    }
    this.parts.push(part);
    this.size += part.length;
    if (this.size > frame.bytes) {
      this.reset();
      return null;
    }
    if (this.parts.length < frame.count) return null;

    const all = new Uint8Array(this.size);
    let offset = 0;
    for (const p of this.parts) {
      all.set(p, offset);
      offset += p.length;
    }
    this.reset();
    if (all.length !== frame.bytes) return null;
    try {
      return JSON.parse(new TextDecoder().decode(all));
    } catch {
      return null;
    }
  }
}
