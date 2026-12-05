# 接入大模型（让桌宠有自己的见解）

桌宠的讲解词默认是「照读原文」——只搬运 PPT 上的字，不编、也不判断。
接上大模型后，它会用口语讲，并且每页最多给一两句**自己的判断**。

## 一、它接受什么样的接口

只要求 **OpenAI 兼容的 `/chat/completions`**，也就是业界最常见的那个格式：

```
POST {base_url}/chat/completions
Authorization: Bearer {api_key}
{"model": "...", "messages": [...], "temperature": 0.3}
```

绝大多数国产和海外服务都兼容，不用改代码。常见填法：

| 服务 | base_url | model 示例 |
|---|---|---|
| DeepSeek | `https://api.deepseek.com/v1` | `deepseek-chat` |
| 阿里百炼 / 通义 | `https://dashscope.aliyuncs.com/compatible-mode/v1` | `qwen-plus` |
| 月之暗面 Kimi | `https://api.moonshot.cn/v1` | `moonshot-v1-8k` |
| 智谱 GLM | `https://open.bigmodel.cn/api/paas/v4` | `glm-4-flash` |
| OpenAI | `https://api.openai.com/v1` | `gpt-4o-mini` |
| 本地 Ollama | `http://127.0.0.1:11434/v1` | `qwen2.5:14b` |

> 本地模型也可以，`api_key` 随便填个非空值（Ollama 不校验）。

## 二、怎么填

编辑 `config/settings.json`：

```json
"llm": {
  "provider": "openai-compatible",
  "base_url": "https://api.deepseek.com/v1",
  "model": "deepseek-chat",
  "api_key": "sk-xxxxxxxx",
  "temperature": 0.3,
  "timeout": 60,
  "max_tokens": 3000,
  "enable_thinking": null
}
```

`max_tokens` 是**单批输出上限**（一批 4 页），默认 3000。
`enable_thinking` 是三态：`true` / `false` 会下发这个字段，`null` 不发——
**OpenAI 官方接口遇到不认识的字段会直接 400**，所以默认不发。

> ⚠ 如果你接的是**思考型模型**（DeepSeek V4、Qwen3 这类，会先吐 `reasoning_content`），
> 见本文第八节，那里有实测数据和必填参数，不然会遇到「返回 0 字符」。

也可以用环境变量临时覆盖（不想把 key 写进文件时）：

```powershell
$env:DESKPET_LLM_BASE_URL="https://api.deepseek.com/v1"
$env:DESKPET_LLM_MODEL="deepseek-chat"
$env:DESKPET_LLM_KEY="sk-xxxxxxxx"
```

改完**必须重新导入那份 PPT**才会重新生成讲解词（缓存键里带模型名，换模型会自动失效）。

## 三、先自检，别直接拖 PPT

```powershell
.\.venv\Scripts\python.exe scripts\check_llm.py
```

或者临时试一套参数（不写回配置）：

```powershell
.\.venv\Scripts\python.exe scripts\check_llm.py --base-url https://api.deepseek.com/v1 --model deepseek-chat --key sk-xxx
```

它会：显示当前配置（key 打码）→ 发一次真实请求并计时 → 打印原始返回 → 做 JSON 校验 →
用 `[事实]/[见解]` 标出每一段。看到「自检通过」再回主程序。

## 四、它到底怎么生成

1. **分批**：每次喂 4 页（形状 id + 文本 + 备注 + 全片大纲），避免一次太长。
2. **两类段落**：
   - `fact`：复述本页写了什么，**不许**补外部事实、不许编数字；
   - `insight`：判断/提醒/建议，必须从本页内容推得出来，开头带「我的判断是…」这类口语标记。
3. **强校验**：锚点必须存在于本页，不存在就置空；单段超 60 字按句硬拆。
4. **失败降级**：JSON 解析失败重试 2 次（退避 1s/3s），整批仍失败就退回本地照读，
   UI 会在讲解稿的 `issues` 里标出来，不会假装成功。
5. **缓存**：键是 `sha256(pptx) + prompt_version + model`，命中就不再花钱。

## 五、见解密度

```json
"script": {
  "insight_max": 1
}
```

- `0`：只讲事实（等于以前的风格）
- `1`（默认）：每页最多一句判断
- `2`：每页最多两句，更像有人在点评

改这个不算改 prompt 版本，但会影响输出——想立刻生效就删掉
`data/cache/<deck_id>/script.json` 再重新导入。

## 六、成本量级

每页约 500–800 tokens 输入、300 tokens 输出。20 页大约 1–2 万 tokens，
按国产模型单价算通常**几分钱一份**。缓存命中后重复播放不再产生费用。

## 七、排错

| 现象 | 原因 |
|---|---|
| `HTTP 401` | key 错或没权限 |
| `HTTP 404` + `Model not exist` | **model 名不是显示名**，见第八节查法 |
| `HTTP 404` | base_url 少了 `/v1` 或多了斜杠 |
| `HTTP 429` | 触发限流/余额不足 |
| `返回 0 字符` / `模型返回空内容` | 思考型模型把 max_tokens 花在 reasoning 上，见第八节 |
| 返回不是 JSON | 模型不支持严格格式，`check_llm.py` 里能看到原文；正式流程会自动重试并降级 |
| 一直卡住 | 网络被墙/代理问题，改 `timeout` 或换服务 |
| 生成的内容编数字 | 把 `insight_max` 调 0，或换更强的模型 |

---

## 八、接思考型模型（2026-10-25 实测，阿里云 MaaS + deepseek-v4.1-flash）

思考型模型会先输出一段 `reasoning_content`（思考过程），再输出 `content`（正文），
**两者共用 `max_tokens` 预算**。预算给小了，正文就是空字符串 —— `check_llm.py`
只会显示「返回 0 字符」，很容易误判成网络问题。

同一套 prompt 的实测对照（demo 单页，3 次独立请求）：

| 参数 | 耗时 | completion tokens | 正文 |
|---|---|---|---|
| 思考开，`max_tokens=1200` | 8.2s | 613 | 263 字（**另有一次返回 0 字符**） |
| 思考开，`max_tokens=4000` | 8.4s | 648 | 277 字 |
| 思考关，`max_tokens=3000` | **2.2s** | **119** | 295 字 |

**结论：这类任务（把结构化内容转成口语）不需要深度推理，关掉思考又快又省，
质量实测没有差别。** 真实 5 页端到端从 11.5s 降到 7.2s，`issues` 也从 2 条变成空。

```json
"llm": {
  "enable_thinking": false,
  "max_tokens": 3000
}
```

> 若服务端不认 `enable_thinking`（OpenAI、部分国产接口），把它设回 `null`，
> 只靠调大 `max_tokens` 兜底。

**model 名要用 API 的 id，不是控制台的显示名。** 例如控制台写
`Deepseek-V4.1-Flash low`，API 里其实叫 `deepseek-v4.1-flash`（带 `low` 的直接 404）。
查法：

```bash
curl -H "Authorization: Bearer $KEY" https://<base_url>/models
```

返回里挑一个能用的 id 填进 `model`。私有实例/专属端点尤其要用这招，
显示名和 id 经常差一个后缀。

**空返回现在会明确报错**（`infra/llm.py::chat`）：正文为空时抛
`模型返回空内容（finish_reason=length，思考 xxx 字）`，让上层重试或降级本地，
不会再把空字符串当成功往下传。
