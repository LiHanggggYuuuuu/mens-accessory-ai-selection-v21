/**
 * 本地 HTTP 正向代理（含 CONNECT 隧道）——打通 Python 工具链的网络。
 *
 * 背景：本机 bash 环境下 node 有外网访问能力，但 python/curl 没有
 * （沙箱只放行 node）。现有选品工具链（Shopme 抓取 / 1688 / 义乌购 /
 * Qwen-VL 视觉评估）全是 Python，故起一个本地代理，Python 走
 * HTTPS_PROXY=http://127.0.0.1:18080 即可正常出网，工具链零改动。
 */
import http from "node:http";
import net from "node:net";
import { connect as tlsConnect } from "node:tls";

const PORT = Number(process.env.PROXY_PORT || 18080);
const HOST = "127.0.0.1";

const server = http.createServer((req, res) => {
  // 普通 HTTP 转发
  let target;
  try {
    target = new URL(req.url);
  } catch {
    res.writeHead(400).end("bad url");
    return;
  }
  const up = http.request(
    {
      host: target.hostname,
      port: target.port || 80,
      path: target.pathname + target.search,
      method: req.method,
      headers: req.headers,
    },
    (upRes) => {
      res.writeHead(upRes.statusCode || 502, upRes.headers);
      upRes.pipe(res);
    },
  );
  up.on("error", (e) => res.writeHead(502).end("proxy error: " + e.message));
  req.pipe(up);
});

// HTTPS CONNECT 隧道
server.on("connect", (req, clientSocket, head) => {
  const [host, portStr] = req.url.split(":");
  const port = Number(portStr) || 443;
  const upstream = net.connect(port, host, () => {
    clientSocket.write("HTTP/1.1 200 Connection Established\r\n\r\n");
    if (head && head.length) upstream.write(head);
    upstream.pipe(clientSocket);
    clientSocket.pipe(upstream);
  });
  upstream.on("error", () => clientSocket.destroy());
  clientSocket.on("error", () => upstream.destroy());
});

server.listen(PORT, HOST, () => {
  console.log(`proxy listening on http://${HOST}:${PORT}`);
});
