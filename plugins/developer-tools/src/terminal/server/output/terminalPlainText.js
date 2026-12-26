// 一条连续的 PTY 流只需记住控制序列类型，不保存半截正文或维护终端屏幕。
const CONTROL = /[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]/g;

export class TerminalPlainText {
  #state;

  constructor(state = "text") {
    if (!["text", "escape", "escapeTail", "osc", "oscEnd", "csi"].includes(state)) {
      throw new TypeError("终端文本解码游标无效");
    }
    this.#state = state;
  }

  get state() {
    return this.#state;
  }

  reset() {
    this.#state = "text";
  }

  push(data) {
    let offset = 0;
    let output = "";
    while (offset < data.length) {
      if (this.#state === "text") {
        CONTROL.lastIndex = offset;
        const control = CONTROL.exec(data);
        if (control === null) return output + data.slice(offset);
        output += data.slice(offset, control.index);
        offset = CONTROL.lastIndex;
        if (control[0] === "\x1b") this.#state = "escape";
        continue;
      }

      const byte = data.charCodeAt(offset);
      if (this.#state === "osc") {
        if (byte === 0x1b) this.#state = "oscEnd";
        else if (byte === 0x07) this.reset();
        else if (byte === 0x0d || byte === 0x0a) {
          // 坏掉的标题不能吞掉下一行普通输出。
          this.reset();
          continue;
        }
      } else if (this.#state === "oscEnd") {
        // ST 可拆到两次读取；若不是 ST，则把前一个 ESC 当作新序列的开始。
        if (byte === 0x5c) this.reset();
        else {
          this.#state = "escape";
          continue;
        }
      } else if (this.#state === "csi") {
        if (byte >= 0x40 && byte <= 0x7e) this.reset();
        else if (byte < 0x20 || byte > 0x3f) {
          this.reset();
          continue;
        }
      } else if (this.#state === "escape" && byte === 0x5b) {
        this.#state = "csi";
      } else if (this.#state === "escape" && byte === 0x5d) {
        this.#state = "osc";
      } else if (byte >= 0x20 && byte <= 0x2f) {
        this.#state = "escapeTail";
      } else if (byte >= 0x30 && byte <= 0x7e) {
        this.reset();
      } else {
        this.reset();
        continue;
      }
      offset += 1;
    }
    return output;
  }
}
