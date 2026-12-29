import { useEffect, useState } from 'react'
import {
  testStudioConfig,
  updateStudioConfig,
  type StudioConfig,
  type StudioConfigTestResult,
} from '../apiStudio'
import { WorkbenchIcon } from './WorkbenchIcon'

export type ModelConfigModalProps = {
  open: boolean
  config: StudioConfig | null
  onClose: () => void
  onSaved: (config: StudioConfig) => void
}

export function ModelConfigModal({ open, config, onClose, onSaved }: ModelConfigModalProps) {
  const [baseUrl, setBaseUrl] = useState('')
  const [model, setModel] = useState('')
  const [apiKey, setApiKey] = useState('')
  const [saving, setSaving] = useState(false)
  const [testing, setTesting] = useState(false)
  const [error, setError] = useState<string | null>(null)
  const [testResult, setTestResult] = useState<StudioConfigTestResult | null>(null)

  useEffect(() => {
    if (!open) return
    setBaseUrl(config?.base_url ?? 'https://api.openai.com/v1')
    setModel(config?.model ?? 'gpt-4o')
    setApiKey('')
    setError(null)
    setTestResult(null)
  }, [open, config])

  useEffect(() => {
    if (!open) return
    const onKey = (event: KeyboardEvent) => {
      if (event.key === 'Escape') {
        event.preventDefault()
        onClose()
      }
    }
    document.addEventListener('keydown', onKey)
    return () => document.removeEventListener('keydown', onKey)
  }, [open, onClose])

  if (!open) return null

  const handleTest = async () => {
    if (testing) return
    setTesting(true)
    setError(null)
    setTestResult(null)
    try {
      const result = await testStudioConfig({
        base_url: baseUrl.trim() || undefined,
        model: model.trim() || undefined,
        ...(apiKey.trim() ? { api_key: apiKey.trim() } : {}),
      })
      setTestResult(result)
    } catch (cause) {
      setTestResult({ ok: false, message: (cause as Error).message })
    } finally {
      setTesting(false)
    }
  }

  const handleSave = async (event: React.FormEvent) => {
    event.preventDefault()
    if (saving) return
    setSaving(true)
    setError(null)
    try {
      const updated = await updateStudioConfig({
        base_url: baseUrl.trim(),
        model: model.trim(),
        ...(apiKey.trim() ? { api_key: apiKey.trim() } : {}),
      })
      onSaved(updated)
      onClose()
    } catch (cause) {
      setError((cause as Error).message)
    } finally {
      setSaving(false)
    }
  }

  const connected = config?.mode === 'llm_connected'

  return (
    <div
      className="studio-modal-backdrop"
      onMouseDown={(event) => {
        if (event.target === event.currentTarget) onClose()
      }}
    >
      <section className="studio-modal" role="dialog" aria-modal="true" aria-label="模型与推理配置">
        <header className="studio-modal-head">
          <div>
            <h2>模型配置</h2>
            <span className="muted" style={{ fontSize: 12 }}>
              支持任意 OpenAI 兼容接口；未配置密钥时仍可运行本地确定性科研验证。
            </span>
          </div>
          <button type="button" className="icon-button" aria-label="关闭模型配置" onClick={onClose}>
            <WorkbenchIcon kind="close" />
          </button>
        </header>

        <div style={{ display: 'flex', alignItems: 'center', gap: 8, flexWrap: 'wrap' }}>
          <span className={`status-pill ${connected ? 'ok' : 'neutral'}`}>
            {connected ? 'LLM 已连接' : '本地确定性模式'}
          </span>
          {config?.api_key_configured && (
            <span className="muted" style={{ fontSize: 11.5 }}>
              当前已保存运行时密钥（留空保持不变）
            </span>
          )}
        </div>

        <form onSubmit={(event) => { void handleSave(event) }}>
          <div className="fld">
            <label htmlFor="studio-base-url">API Base URL</label>
            <input
              id="studio-base-url"
              aria-label="API Base URL"
              value={baseUrl}
              placeholder="https://api.openai.com/v1"
              onChange={(event) => setBaseUrl(event.target.value)}
            />
          </div>

          <div className="fld">
            <label htmlFor="studio-model-name">模型名称</label>
            <input
              id="studio-model-name"
              aria-label="模型名称"
              value={model}
              placeholder="gpt-4o / deepseek-reasoner / claude-sonnet-4"
              onChange={(event) => setModel(event.target.value)}
            />
          </div>

          <div className="fld">
            <label htmlFor="studio-api-key">API Key（仅驻留内存，不回显明文）</label>
            <input
              id="studio-api-key"
              aria-label="API Key"
              type="password"
              autoComplete="off"
              value={apiKey}
              placeholder={config?.api_key_configured ? '••••••••••••••••（留空沿用当前密钥）' : 'sk-...'}
              onChange={(event) => setApiKey(event.target.value)}
            />
          </div>

          {error && <div className="notice err" role="alert">{error}</div>}

          {testResult && (
            <div className={`notice ${testResult.ok ? '' : 'err'}`} role="status">
              <strong>{testResult.ok ? '连通性测试通过' : '连通性测试失败'}</strong>
              {' · '}
              {testResult.message}
              {testResult.latency_ms != null && (
                <span className="tabular-nums"> ({Math.round(testResult.latency_ms)} ms)</span>
              )}
            </div>
          )}

          <footer className="studio-modal-foot">
            <button
              type="button"
              className="btn"
              disabled={testing || saving}
              onClick={() => { void handleTest() }}
            >
              {testing ? '正在测试…' : '测试连通性'}
            </button>
            <div style={{ display: 'flex', gap: 8 }}>
              <button type="button" className="btn ghost" disabled={saving} onClick={onClose}>
                取消
              </button>
              <button type="submit" className="btn primary" disabled={saving}>
                {saving ? '保存中…' : '保存配置'}
              </button>
            </div>
          </footer>
        </form>
      </section>
    </div>
  )
}
