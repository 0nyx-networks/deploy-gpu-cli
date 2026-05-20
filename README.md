# deploy-gpu-cli

**RunPod** の GPU Pod へコンテナを **1コマンドでデプロイ + 後始末** までやる CLI。

- **Tailscale auth-key を都度発行** (ephemeral / 1度きり / 10分有効)
- **同名 Offline デバイスを事前削除** → Tailscale 上の重複名衝突を回避
- **GPU type / 国 / VRAM / 価格** で自動候補検索
- **国優先度リスト** (例: JP→US) に従い在庫が見つかるまで順次リトライ
- **登録待機** (`--wait`) → 成功で auth-key を自動 revoke
- **destroy 時に RunPod 側消滅確認 + Tailscale デバイス削除**
- **ラベル指名** (`ollama` / `comfyui` 等) でも pod id でも操作可

## 構成

```
app/
  config.py     - 設定 / プロファイル読み込み (pydantic Settings)
  runpod.py     - RunPod SDK ラッパー (runpod-python)
  tailscale.py  - Tailscale REST クライアント
  deploy.py     - 一連の処理オーケストレーション
  cli.py        - typer ベースの CLI (deploy-gpu-cli)
  api.py        - FastAPI HTTP ラッパー (POST /deploy, GET /pods)
templates/
  _shared/onstart.sh
  ollama/profile.json
  comfyui/profile.json
.env            - API キー (gitignore 対象)
```

## セットアップ

```bash
cd /opt/deploy-gpu-cli
pip install -e .

cp .env.example .env
# RUNPOD_API_KEY / TAILSCALE_API_KEY / TAILSCALE_TAILNET を埋める
```

`pip install -e .` で **`deploy-gpu-cli`** コマンドが PATH に登録されます。`python -m app` でも同じです。

### .env キー一覧

```env
RUNPOD_API_KEY=...            # 必須
TAILSCALE_API_KEY=tskey-api-...
TAILSCALE_TAILNET=-           # `-` で自分の tailnet を自動解決
TAILSCALE_TAGS=tag:cloud-gpu-pods
SSH_PUBLIC_KEY="ssh-ed25519 AAAA... user@host"
```

### bash 補完 (任意)

```bash
deploy-gpu-cli --install-completion bash
exec bash
```

### Tailscale 側の準備

1. <https://login.tailscale.com/admin/settings/keys> で **API access token (PAT)** を発行
2. ACL に使用するタグを `tagOwners` として登録
   ```json
   "tagOwners": { "tag:cloud-gpu-pods": ["autogroup:admin"] }
   ```

### RunPod 側の準備

1. <https://www.runpod.io/console/user/settings> で API key を発行 (graphql R/W + api.runpod.ai R/W)
2. `.env` の `RUNPOD_API_KEY` に設定
3. `SSH_PUBLIC_KEY` を `.env` に入れると Pod の `PUBLIC_KEY` env 経由で `~/.ssh/authorized_keys` に追記される

---

## デプロイ

> **既定は実行** (deploy)。計画のみ確認は `--dry-run`。
> Tailscale 登録待機は **デフォルト off** (`--no-wait`)。`--wait` で最大 300秒ブロック。

```bash
# 本実行
deploy-gpu-cli deploy ollama
deploy-gpu-cli deploy comfyui -v

# 計画のみ表示
deploy-gpu-cli deploy ollama --dry-run

# Tailscale 登録まで待機
deploy-gpu-cli deploy ollama --wait

# Pod 名 (label / Tailscale hostname) を上書き
deploy-gpu-cli deploy ollama --name ollama-dev

# GPU type を直接指名 (検索スキップ)
deploy-gpu-cli deploy ollama --gpu-type-id "NVIDIA GeForce RTX 5090"

# 待機タイムアウトを延長
deploy-gpu-cli deploy comfyui --wait --wait-timeout 600
```

### 内部フロー

1. `name` を DNS-safe に正規化
2. **Pre-flight**: RunPod 上に同名 Pod があれば即エラー (二重課金回避)
3. Tailscale で同名 **Offline** デバイスを削除
4. ephemeral auth-key を発行 (`expirySeconds=600`)
5. `runpod.get_gpus()` の GPU カタログを `search.gpu_name` (エイリアス + 部分一致) でフィルタ
   → マッチした各 GPU type を `get_gpu(id)` で詳細取得し `max_dph` で篩い、安い順に並べる
6. `geolocation` の優先順位 (JP→US→…) × GPU 候補 で **総当たり**。在庫が出るまで `create_pod` を再試行
7. onstart スクリプトを base64 で `dockerArgs` に埋め込み (RunPod は onstart 専用フィールドが無い)
8. **Tailscale 登録待機** → 成功で auth-key を即 revoke

---

## Pod 管理

`<target>` には **pod id** または **label** を渡せる。

```bash
deploy-gpu-cli pods                   # Pod 一覧
deploy-gpu-cli status                 # Pod 詳細一覧
deploy-gpu-cli status ollama
deploy-gpu-cli status <pod-id>

deploy-gpu-cli logs ollama            # runtime/status の要約のみ
                                      # (詳細ログは `runpodctl get logs <id>` か Web Console)

deploy-gpu-cli stop ollama
deploy-gpu-cli start ollama

deploy-gpu-cli destroy ollama         # 確認プロンプトあり (default N)
deploy-gpu-cli destroy ollama -y
deploy-gpu-cli destroy ollama --skip-tailscale
```

`destroy` の処理順:

1. label / id を捕捉
2. RunPod 側 `terminate_pod`
3. **消滅をポーリングして確認**
4. 同名 Tailscale デバイスを **online/offline 問わず** 全削除

---

## 候補のプレビュー / 診断

```bash
deploy-gpu-cli offers ollama --limit 20   # 検索フィルタ通過後の GPU 候補
deploy-gpu-cli ts-find ollama             # Tailscale 上の同名/類似デバイス
deploy-gpu-cli ts-purge ollama            # 同名 Offline デバイスを掃除
```

`deploy --dry-run` の出力には **上位5候補** が `raw.top_candidates` に入る。

---

## HTTP API

```bash
deploy-gpu-cli serve --host 127.0.0.1 --port 8000

# デプロイ
curl -X POST localhost:8000/deploy \
  -H 'content-type: application/json' \
  -d '{"target":"ollama","wait_for_tailscale":true,"wait_timeout":300}'

curl localhost:8000/pods
curl localhost:8000/healthz
```

---

## プロファイルのカスタマイズ

`templates/<target>/profile.json`:

```jsonc
{
  "name": "ollama",
  "image": "m10i1986/ollama-running-on-gpupods:latest",
  "disk_gb": 32,
  "onstart_script": "_shared/onstart.sh",   // base64 で dockerArgs に注入
  "runtype": "ssh",
  "env": {
    "TAILSCALE_HOSTNAME": "ollama",         // ← Pod 名 + Tailscale hostname
    "TAILSCALE_TAG": "cloud-gpu-pods"       // ← prefix `tag:` は自動付与
    // TAILSCALE_AUTHKEY は deploy 時に自動注入
    // SSH_PUBLIC_KEY が設定済なら PUBLIC_KEY も自動注入
  },
  "exposed_ports": [],
  "search": {
    "gpu_name": ["RTX 5090"],                // 別名/部分一致でカタログにマッピング
    "gpu_ram_gb_min": 32,                    // GPU VRAM(GB) のクライアント側下限
    "num_gpus": 1,
    "max_dph": 1.0,                          // 上限 USD/hour
    "region": ["AP-JP-1", "JP"],             // DC ID または国コードの優先リスト。末尾に「指定なし」が自動付加
    "cloud_type": "SECURE",                  // "SECURE" | "COMMUNITY" | "ALL"
    "volume_gb": 0,                          // 永続ボリューム GB (0 なら無し)
    "volume_mount_path": "/workspace",
    "network_volume_id": null,               // 既存 network volume を attach する場合
    "container_disk_gb": 32,
    "min_vcpu_per_gpu": 4,                   // UI "vCPUs / GPU"。pod 全体には num_gpus 倍で送信
    "min_ram_per_gpu_gb": 16,                // UI "RAM / GPU"。同上
    "min_download_mbps": 400,                // UI "Internet speed" (Mbps)
    "min_upload_mbps": null,
    "support_public_ip": false,
    "cuda_versions": ["12.8", "13.0"]        // UI "CUDA versions"。allowed_cuda_versions に渡る
  }
}
```

### 主な search フィールド

| フィールド | 意味 |
| --- | --- |
| `gpu_name` | GPU type id / 別名 (`rtx5090`, `h100` 等)。カタログに対し substring 一致 |
| `gpu_ram_gb_min` | catalog `memoryInGb >= X`（GPU VRAM の下限）|
| `max_dph` | `get_gpu(id)` の最安価格と比較 |
| `region` | DC ID (`AP-JP-1` 等、`-` を含む) または国コード (`JP`) の優先リスト。順に試行し、最後に「指定なし」も自動で追加 |
| `cloud_type` | RunPod の `cloud_type` (SECURE 推奨) |
| `volume_gb` / `volume_mount_path` | 永続ボリュームの容量とマウント先 |
| `container_disk_gb` | コンテナの ephemeral disk |
| `min_vcpu_per_gpu` / `min_ram_per_gpu_gb` | UI 同名項目。SDK には `num_gpus` 倍した pod 全体値で送信 |
| `min_download_mbps` / `min_upload_mbps` | RunPod の `minDownload` / `minUpload` (Mbps) |
| `support_public_ip` | RunPod に Public IP を要求するか (Tailscale 利用なら通常 false) |
| `cuda_versions` | 許容 CUDA バージョンのリスト (`allowedCudaVersions`)。空なら無指定 |

### SSH 鍵の挙動

`SSH_PUBLIC_KEY` を `.env` に入れると `PUBLIC_KEY` env としてコンテナに渡され、公式 RunPod イメージが `~/.ssh/authorized_keys` に追記します。

### onstart スクリプトの埋め込み

RunPod には onstart 専用フィールドが無いため、`templates/_shared/onstart.sh` を base64 化して以下の形で `dockerArgs` に注入します:

```text
bash -lc 'echo <BASE64> | base64 -d | bash'
```

イメージの ENTRYPOINT/CMD を上書きしたくない場合は profile.json から `onstart_script` を外してください (現状は必須項目なので、ダミーで `_shared/onstart.sh` を指してもよい)。

---

## 注意

- **ephemeral auth-key**: Pod 停止 = Tailscale ノード自動削除。`stop` → `start` の再接続では `tailscaled` が node-key を保持しているので auth-key 不要
- RunPod の `RTX 5090 SECURE` は ~$0.99/h、`COMMUNITY` は ~$0.69/h。`max_dph` を 0.5 などに絞ると候補が 0 件になる
- `destroy` の確認プロンプトは `-y` で抑止可
- RunPod の公開 API では container ログを取得できない。`logs` コマンドは runtime/status の要約のみを返す。詳細は `runpodctl get logs <id>` か Web Console を参照
