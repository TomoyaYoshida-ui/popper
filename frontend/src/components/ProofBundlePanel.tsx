import { useEffect, useState, type ChangeEvent } from 'react'
import {
  exportProofBundle,
  verifyProofBundle,
  type ProofBundleVerificationResult,
  type ResearchRunState,
} from '../api'
import { isRunIntegrityLocked } from '../scientificClaim'

const CHUNK_SIZE = 8192

export function uint8ArrayToBase64(bytes: Uint8Array): string {
  let binary = ''
  for (let offset = 0; offset < bytes.length; offset += CHUNK_SIZE) {
    const end = Math.min(offset + CHUNK_SIZE, bytes.length)
    let chunk = ''
    for (let i = offset; i < end; i++) {
      chunk += String.fromCharCode(bytes[i])
    }
    binary += chunk
  }
  return btoa(binary)
}

function triggerZipDownload(bytes: Uint8Array, filename: string) {
  if (typeof URL === 'undefined' || typeof URL.createObjectURL !== 'function') return
  const copy = new Uint8Array(bytes.byteLength)
  copy.set(bytes)
  const blob = new Blob([copy.buffer], { type: 'application/zip' })
  const url = URL.createObjectURL(blob)
  const anchor = document.createElement('a')
  anchor.href = url
  anchor.download = filename
  anchor.style.display = 'none'
  document.body.appendChild(anchor)
  anchor.click()
  document.body.removeChild(anchor)
  if (typeof URL.revokeObjectURL === 'function') {
    window.setTimeout(() => URL.revokeObjectURL(url), 1000)
  }
}

export type ProofBundlePanelProps = {
  run: ResearchRunState
}

export function ProofBundlePanel({ run }: ProofBundlePanelProps) {
  const studyId = run.manifest?.study_id ?? ''
  const integrityLocked = isRunIntegrityLocked(run)

  const [busy, setBusy] = useState(false)
  const [error, setError] = useState<string | null>(null)
  const [exportedInfo, setExportedInfo] = useState<{
    filename: string
    bundleSha256: string | null
    bytesLength: number
  } | null>(null)
  const [receipt, setReceipt] = useState<ProofBundleVerificationResult | null>(null)
  const [requireSignature, setRequireSignature] = useState(false)
  const [publicKeyPem, setPublicKeyPem] = useState('')

  useEffect(() => {
    setError(null)
    setExportedInfo(null)
    setReceipt(null)
  }, [studyId, run.run_dir])

  const handleCompileExportAndVerify = async () => {
    if (!studyId || integrityLocked || busy) return
    setBusy(true)
    setError(null)
    setReceipt(null)
    try {
      const exported = await exportProofBundle(studyId, 'v2')
      setExportedInfo({
        filename: exported.filename,
        bundleSha256: exported.bundleSha256,
        bytesLength: exported.bytes.byteLength,
      })
      triggerZipDownload(exported.bytes, exported.filename)
      const b64 = uint8ArrayToBase64(exported.bytes)
      const verified = await verifyProofBundle(b64, {
        ...(publicKeyPem.trim() ? { public_key_pem: publicKeyPem.trim() } : {}),
        require_signature: requireSignature,
      })
      setReceipt(verified)
    } catch (err) {
      setError((err as Error).message)
    } finally {
      setBusy(false)
    }
  }

  const handleUploadVerify = async (event: ChangeEvent<HTMLInputElement>) => {
    const file = event.target.files?.[0]
    event.target.value = ''
    if (!file || busy) return
    setBusy(true)
    setError(null)
    setReceipt(null)
    try {
      const buffer = await file.arrayBuffer()
      const bytes = new Uint8Array(buffer)
      const b64 = uint8ArrayToBase64(bytes)
      const verified = await verifyProofBundle(b64, {
        ...(publicKeyPem.trim() ? { public_key_pem: publicKeyPem.trim() } : {}),
        require_signature: requireSignature,
      })
      setExportedInfo({
        filename: file.name,
        bundleSha256: verified.bundle_sha256 ?? null,
        bytesLength: bytes.byteLength,
      })
      setReceipt(verified)
    } catch (err) {
      setError((err as Error).message)
    } finally {
      setBusy(false)
    }
  }

  return (
    <section className="section box proof-bundle-panel" aria-label="Proof Bundle 导出与离线验真">
      <div className="panel-heading" style={{ marginBottom: 8 }}>
        <div>
          <span className="step-kicker">PORTABLE PROOF BUNDLE V2</span>
          <h2 style={{ fontSize: 16, marginTop: 2 }}>一键编译导出与离线验真</h2>
        </div>
        <span className="muted" style={{ fontSize: 12 }}>通过认证路由与 X-Popper-Token 导出 · 零保留集泄露</span>
      </div>

      <p className="muted" style={{ fontSize: 12, marginBottom: 10 }}>
        将当前 Study 的事件链、CodeRevision、诊断归因（DIAG-*）、演化谱系与实时编译状态打包为便携 Proof Bundle v2 ZIP，
        并在本地无工作区依赖的沙箱重放器中完成哈希、保留集隔离与结论重算验真。
      </p>

      {integrityLocked && (
        <div className="notice err" data-liveness="integrity_locked" style={{ marginBottom: 10 }}>
          <strong>完整性锁定：</strong>
          当前 Study 未通过完整性校验，已禁止编译导出新的 Proof Bundle；仍可上传已有 <code>.zip</code> 包进行离线验真检查。
        </div>
      )}

      <div style={{ display: 'flex', flexWrap: 'wrap', gap: 10, alignItems: 'center' }}>
        <button
          type="button"
          className="btn primary"
          disabled={!studyId || integrityLocked || busy}
          onClick={() => void handleCompileExportAndVerify()}
        >
          {busy ? '正在编译、导出并验真…' : '一键编译、导出并验真 Proof Bundle v2'}
        </button>

        <label className="btn" style={{ cursor: busy ? 'not-allowed' : 'pointer' }}>
          上传本地 .zip 离线验真
          <input
            aria-label="上传本地 Proof Bundle ZIP 离线验真"
            type="file"
            accept=".zip,application/zip"
            disabled={busy}
            style={{ display: 'none' }}
            onChange={(event) => void handleUploadVerify(event)}
          />
        </label>
      </div>

      <details className="resource-technical" style={{ marginTop: 10 }}>
        <summary>可选 Ed25519 验签选项</summary>
        <div className="fld" style={{ marginTop: 8 }}>
          <label style={{ display: 'flex', alignItems: 'center', gap: 8, flexDirection: 'row' }}>
            <input
              type="checkbox"
              checked={requireSignature}
              onChange={(event) => setRequireSignature(event.target.checked)}
              style={{ width: 'auto' }}
            />
            <span>强制要求 Ed25519 签名验证通过</span>
          </label>
        </div>
        <div className="fld">
          <label>Ed25519 公钥 PEM（可选）</label>
          <textarea
            aria-label="Ed25519 公钥 PEM"
            placeholder="-----BEGIN PUBLIC KEY----- ..."
            value={publicKeyPem}
            onChange={(event) => setPublicKeyPem(event.target.value)}
            rows={2}
          />
        </div>
      </details>

      {error && (
        <div className="notice err" style={{ marginTop: 10 }}>
          {error}
        </div>
      )}

      {exportedInfo && (
        <div className="muted" style={{ fontSize: 12, marginTop: 10 }}>
          已加载包：<code>{exportedInfo.filename}</code>（{exportedInfo.bytesLength} bytes
          {exportedInfo.bundleSha256 ? ` · SHA-256 ${exportedInfo.bundleSha256}` : ''}）
        </div>
      )}

      {receipt && (
        <div
          className={`notice bundle-receipt ${receipt.ok ? '' : 'err'}`}
          data-verify-ok={String(receipt.ok)}
          style={{ marginTop: 10 }}
        >
          <div style={{ display: 'flex', justifyContent: 'space-between', flexWrap: 'wrap', gap: 8 }}>
            <strong>{receipt.ok ? 'Proof Bundle 离线验真通过' : 'Proof Bundle 验真失败（存在篡改或违规）'}</strong>
            <code>{receipt.verification_level}</code>
          </div>
          <div style={{ marginTop: 4, fontSize: 12.5 }}>{receipt.reason}</div>

          <dl className="resource-facts" style={{ marginTop: 10, marginBottom: 4 }}>
            <div>
              <dt>Study 结果</dt>
              <dd>{receipt.study_outcome ?? '—'} {receipt.study_id ? `(${receipt.study_id})` : ''}</dd>
            </div>
            <div>
              <dt>保留集隔离</dt>
              <dd>{receipt.holdout_labels_excluded ? '已确认零保留集标签/路径泄露' : '未确认 / 存在风险'}</dd>
            </div>
            <div>
              <dt>Bundle SHA-256</dt>
              <dd><code>{receipt.bundle_sha256 ?? '—'}</code></dd>
            </div>
            <div>
              <dt>核心计数</dt>
              <dd>
                Claim {receipt.claim_count ?? 0} ·
                Observation {receipt.observation_count ?? 0} ·
                Judgment {receipt.judgment_count ?? 0} ·
                Revision {receipt.revision_count ?? 0}
                {receipt.diagnostic_count != null && ` · DIAG ${receipt.diagnostic_count}`}
                {receipt.lineage_edge_count != null && ` · 谱系边 ${receipt.lineage_edge_count}`}
                {receipt.failure_mode_count != null && ` · 死胡同 ${receipt.failure_mode_count}`}
              </dd>
            </div>
            <div>
              <dt>Ed25519 签名</dt>
              <dd>
                {receipt.signed
                  ? (receipt.signature_verified ? '已签名且验证通过' : '已签名但未通过验证')
                  : '未签名（仅 SHA-256 与 SQLite 哈希链完整验真）'}
              </dd>
            </div>
          </dl>

          {receipt.multiplicity_audit && (
            <details className="resource-technical" style={{ marginTop: 8 }}>
              <summary>多重假设检验审计（multiplicity_audit）</summary>
              <pre style={{ fontSize: 11 }}>{JSON.stringify(receipt.multiplicity_audit, null, 2)}</pre>
            </details>
          )}
        </div>
      )}
    </section>
  )
}
