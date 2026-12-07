# 🔒 私服网关教程：把订阅链接藏起来

> 你的仓库是**公开的**（这样 GitHub 白送无限次自动刷新）。
> 但公开仓库的订阅链接谁都能访问。这道"网关"就是给链接加一把钥匙：
> 别人就算知道你仓库地址，没有那串钥匙也拿不到节点。

---

## 🧠 一句话原理

```
你的代理软件  →  Cloudflare 网关（带钥匙）  →  你的公开仓库（拿节点）
外人          →  Cloudflare 网关（没钥匙）  →  404，什么都拿不到
```

Cloudflare 免费送你一个网址，网关只认带钥匙的地址。你的软件填带钥匙的地址，外人猜不到。

---

## 📝 三步搞定

### 第 1 步：准备一个 Cloudflare 账号

1. 打开 https://dash.cloudflare.com 注册/登录（免费）。
2. 左侧菜单找到 **Workers 和 Pages** → **Worker** → **创建 Worker**。
3. 名字随便起，比如 `my-node-gateway`，点部署。

### 第 2 步：粘贴网关代码

创建后点 **编辑代码**，把里面默认内容**全部删掉**，粘贴下面这段，然后改 3 个地方：

```javascript
// ===== 只改这 3 行 =====
const OWNER  = "你的GitHub用户名";        // 比如 lucas8864
const REPO   = "freesub";                  // 你的仓库名，一般就是 freesub
const SECRET = "一串只有你知道的钥匙";      // 比如 a7Kx9mQp2Z  —— 别用空格
// =======================

// 允许对外提供的文件白名单（不用改）
const ALLOW = new Set([
  "clash.yaml", "v2ray.txt", "singbox.json", "base64.txt",
  "mihomo.yaml", "all.yaml"
]);

export default {
  async fetch(request) {
    const url = new URL(request.url);
    const parts = url.pathname.split("/").filter(Boolean);

    // 路径必须是 /<钥匙>/<文件名>，否则一律 404
    if (parts.length !== 2 || parts[0] !== SECRET || !ALLOW.has(parts[1])) {
      return new Response("Not Found", { status: 404 });
    }

    // 从公开的 jsdelivr CDN 取文件（快、免翻、不消耗 GitHub 流量）
    const file = parts[1];
    const target = `https://cdn.jsdelivr.net/gh/${OWNER}/${REPO}@main/output/${file}`;
    const res = await fetch(target, {
      headers: { "User-Agent": "Mozilla/5.0" },
      cf: { cacheTtl: -1 }              // 不缓存，永远拿最新的
    });

    if (!res.ok) return new Response("Upstream Error: " + res.status, { status: 502 });

    const type = file.endsWith(".json")
      ? "application/json; charset=utf-8"
      : "text/plain; charset=utf-8";
    return new Response(await res.text(), {
      headers: {
        "Content-Type": type,
        "Cache-Control": "no-store"
      }
    });
  }
};
```

3 个地方改完，点右上角 **部署**。

### 第 3 步：拿到你的专属订阅地址

部署后，Worker 会给你一个网址，形如：

```
https://my-node-gateway.你的用户名.workers.dev
```

把你设的钥匙和文件名拼上去，就是你的订阅链接：

| 用途 | 订阅地址 |
|------|----------|
| Clash / Mihomo | `https://my-node-gateway.你的用户名.workers.dev/a7Kx9mQp2Z/clash.yaml` |
| v2rayN | `https://my-node-gateway.你的用户名.workers.dev/a7Kx9mQp2Z/v2ray.txt` |
| sing-box | `https://my-node-gateway.你的用户名.workers.dev/a7Kx9mQp2Z/singbox.json` |

> ⚠️ 上面 `a7Kx9mQp2Z` 要换成你自己在第 2 步设的那串钥匙。

把对应那条填进你的代理软件订阅里就行。外人访问这个网址但没带对钥匙 → 只会看到 404。

---

## ✅ 检查是否成功

浏览器打开你拼好的 Clash 订阅地址：
- 能看到一大堆 `proxies:` 开头的配置文字 → 成功 ✅
- 看到 `Not Found` → 钥匙或文件名没拼对，回去核对
- 看到 `Upstream Error` → 仓库还没跑过第一次（等自动任务跑完就有）

---

## ❓ 常见问题

**Q：一定要配这个网关吗？**
不配也能用，直接用仓库的公开链接（README 里有）。网关只是"藏链接"，防止别人蹭你的节点。免费节点本来就是公开的，介意被蹭就配，不介意可跳过。

**Q：钥匙泄露了怎么办？**
把 Worker 代码里的 `SECRET` 改成一串新的，重新部署，旧链接立刻失效。

**Q：Cloudflare 也免费吗？**
Worker 免费额度每天 10 万次请求，你自己几个人用绰绰有余，一分钱不花。
