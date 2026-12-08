/*
 * hook_qqmusic.js —— 借运行中的 QQ 音乐客户端解密 .mflac / .mgg
 *
 * 原理：不自己算密钥，而是调用 QQMusic.exe 进程里自带的解密引擎
 *       （QQMusicCommon.dll 的 C++ 类 EncAndDesMediaFile），
 *       让客户端自己完成"取钥 + 解密"，再把明文读出来。
 *
 * 思路来源（保留署名）：
 *   - yllhwa/decrypt-mflac-frida     https://github.com/yllhwa/decrypt-mflac-frida
 *   - luyikk/qqmusic_decrypt         https://github.com/luyikk/qqmusic_decrypt
 * 本脚本在两者基础上加固了三点：
 *   1) 按精确签名匹配实例方法，区分重载与静态版本，避免拿错函数产出坏数据；
 *   2) 惰性初始化（Frida 17 顶层调用 Module API 会吞掉 rpc.exports 注册）；
 *   3) 出错时抛带上下文的异常，而不是静默返回。
 */
"use strict";

const TARGET_DLL = "QQMusicCommon.dll";

function listExports(dll) {
  if (typeof Module.enumerateExports === "function") {
    return Module.enumerateExports(dll);
  }
  return Process.getModuleByName(dll).enumerateExports();
}

function resolveEngine(dll) {
  const out = { ctor: null, dtor: null, open: null, getSize: null, read: null };
  const exports = listExports(dll);
  for (const item of exports) {
    const name = item.name;
    if (name.indexOf("EncAndDesMediaFile") === -1) continue;
    if (name.startsWith("??0EncAndDesMediaFile") && name.endsWith("@@QAE@XZ")) {
      out.ctor = item.address;
    } else if (name.startsWith("??1EncAndDesMediaFile") && name.endsWith("@@QAE@XZ")) {
      out.dtor = item.address;
    } else if (name.indexOf("?Open@EncAndDesMediaFile@@QAE_NPB_W_N1@Z") !== -1) {
      out.open = item.address;
    } else if (name.indexOf("?GetSize@EncAndDesMediaFile@@QAEKXZ") !== -1) {
      out.getSize = item.address;
    } else if (name.indexOf("?Read@EncAndDesMediaFile@@QAEKPAEK_J@Z") !== -1) {
      out.read = item.address;
    }
  }
  if (!out.ctor || !out.dtor || !out.open || !out.getSize || !out.read) {
    throw new Error(
      "在 " + dll + " 里找不到 EncAndDesMediaFile 的完整方法集，" +
      "客户端版本可能变了"
    );
  }
  return out;
}

let engine = null;

function getEngine() {
  if (engine !== null) return engine;
  const f = resolveEngine(TARGET_DLL);
  engine = {
    Ctor: new NativeFunction(f.ctor, "pointer", ["pointer"], "thiscall"),
    Dtor: new NativeFunction(f.dtor, "void", ["pointer"], "thiscall"),
    Open: new NativeFunction(f.open, "bool", ["pointer", "pointer", "bool", "bool"], "thiscall"),
    GetSize: new NativeFunction(f.getSize, "uint32", ["pointer"], "thiscall"),
    Read: new NativeFunction(f.read, "uint", ["pointer", "pointer", "uint32", "uint64"], "thiscall"),
  };
  return engine;
}

rpc.exports = {
  // 返回解密后的字节数；失败抛异常
  decrypt: function (srcPath, dstPath) {
    const api = getEngine();
    const obj = Memory.alloc(0x28);
    api.Ctor(obj);
    try {
      const src = Memory.allocUtf16String(srcPath);
      if (!api.Open(obj, src, 1, 0)) {
        throw new Error("EncAndDesMediaFile::Open 失败：" + srcPath);
      }
      const size = api.GetSize(obj);
      if (size <= 0) {
        throw new Error("引擎报告文件长度为 0：" + srcPath);
      }
      const buf = Memory.alloc(size);
      api.Read(obj, buf, size, 0);
      const data = buf.readByteArray(size);
      const file = new File(dstPath, "wb");
      file.write(data);
      file.close();
      return size;
    } finally {
      api.Dtor(obj);
    }
  },
};
