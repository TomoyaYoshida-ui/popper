import { useEffect, useState } from 'react'
import { fetchRevision, type RevisionDetail } from '../api'
import type { InspectorItem } from '../workbench'
import { WorkbenchIcon } from './WorkbenchIcon'

export type InspectorDrawerProps = {
  item: InspectorItem | null
  onClose: () => void
  onSelectItem?: (item: InspectorItem) => void
}

const KIND_META: Record<InspectorItem['kind'], { tag: string; label: string }> = {
  obs: { tag: 'OBS', label: '实验观测回执' },
  rev: { tag: 'REV', label: '不可变代码修订' },
  diag: { tag: 'DIAG', label: '开发集误差归因' },
  citation: { tag: 'REF', label: '文献引用溯源' },
  ft: { tag: 'FT', label: '原文摘录溯源' },
  claim: { tag: 'CLAIM', label: '科学声明绑定' },
  mechanism: { tag: 'MECH', label: '因果机制验证' },
  paper: { tag: 'PAPER', label: '证明论文产物' },
  swarm_envelope: { tag: 'SWARM', label: '群体辩论信封' },
}

function renderDiffLines(diff: string) {
  return diff.split('\n').map((line, index) => {
    const cls = line.startsWith('+++') || line.startsWith('---')
      ? 'diff-line meta'
      : line.startsWith('@@')
        ? 'diff-line hunk'
        : line.startsWith('+')
          ? 'diff-line add'
          : line.startsWith('-')
            ? 'diff-line del'
            : 'diff-line'
    return <div key={index} className={cls}>{line || ' '}</div>
  })
}

export function InspectorDrawer({ item, onClose, onSelectItem }: InspectorDrawerProps) {
  const [loadedRev, setLoadedRev] = useState<RevisionDetail | null>(null)
  const [revLoading, setRevLoading] = useState(false)
  const [revError, setRevError] = useState<string | null>(null)
  const [copied, setCopied] = useState(false)

  useEffect(() => {
    if (!item) return
    const onKey = (event: KeyboardEvent) => {
      if (event.key === 'Escape') {
        event.preventDefault()
        onClose()
      }
    }
    document.addEventListener('keydown', onKey)
    return () => document.removeEventListener('keydown', onKey)
  }, [item, onClose])

  useEffect(() => {
    setCopied(false)
    setLoadedRev(null)
    setRevError(null)
    setRevLoading(false)
    if (!item || item.kind !== 'rev' || item.diff !== undefined) return
    let alive = true
    setRevLoading(true)
    fetchRevision(item.id)
      .then((detail) => { if (alive) setLoadedRev(detail) })
      .catch((cause) => { if (alive) setRevError((cause as Error).message) })
      .finally(() => { if (alive) setRevLoading(false) })
    return () => { alive = false }
  }, [item])

  if (!item) return null

  const meta = KIND_META[item.kind]
  const copyId = () => {
    void navigator.clipboard?.writeText(item.id).then(() => {
      setCopied(true)
      window.setTimeout(() => setCopied(false), 1500)
    }).catch(() => undefined)
  }

  return (
    <aside className="inspector-drawer" aria-label="证据溯源下钻抽屉">
      <header className="inspector-header">
        <div className="inspector-heading">
          <span className="inspector-tag">{meta.tag}</span>
          <div className="inspector-title-group">
            <strong className="inspector-title">{item.title || meta.label}</strong>
            <code className="inspector-id">{item.id}</code>
          </div>
        </div>
        <div className="inspector-actions">
          <button
            type="button"
            className="icon-button"
            title={copied ? '已复制标识' : '复制标识'}
            aria-label="复制对象标识"
            onClick={copyId}
          >
            <WorkbenchIcon kind="copy" />
          </button>
          <button
            type="button"
            className="icon-button"
            title="关闭检查器 (Esc)"
            aria-label="关闭检查器"
            onClick={onClose}
          >
            <WorkbenchIcon kind="close" />
          </button>
        </div>
      </header>

      <div className="inspector-body">
        {item.kind === 'obs' && (
          <>
            {item.receiptIntegrityOk === false && (
              <div className="inspector-alert danger">
                回执完整性校验失败：制品 SHA-256 不匹配或缺失。
              </div>
            )}
            <div className="inspector-kpi-strip">
              <div className="inspector-kpi">
                <span>观测值</span>
                <strong className="tabular-nums">
                  {item.value != null ? String(item.value) : '—'}
                  {item.unit ? ` ${item.unit}` : ''}
                </strong>
              </div>
              <div className="inspector-kpi">
                <span>不确定度</span>
                <strong className="tabular-nums">{item.uncertainty != null ? `±${item.uncertainty}` : '—'}</strong>
              </div>
            </div>
            <dl className="inspector-facts">
              <div><dt>Scope</dt><dd><code>{item.scope ?? '—'}</code></dd></div>
              <div><dt>Run</dt><dd><code>{item.runId ?? '—'}</code></dd></div>
              <div><dt>制品 SHA-256</dt><dd><code className="hash-mono">{item.artifactSha256 ?? '—'}</code></dd></div>
              <div>
                <dt>回执校验</dt>
                <dd>
                  <span className={`status-pill ${item.receiptIntegrityOk === false ? 'bad' : 'ok'}`}>
                    {item.receiptIntegrityOk === false ? '校验失败' : '回执完整'}
                  </span>
                </dd>
              </div>
            </dl>
            {item.receipt && (
              <details className="inspector-fold" open>
                <summary>回执载荷</summary>
                <pre className="inspector-pre">{JSON.stringify(item.receipt, null, 2)}</pre>
              </details>
            )}
          </>
        )}

        {item.kind === 'rev' && (() => {
          const diff = item.diff !== undefined ? item.diff : loadedRev?.diff
          const manifest = item.manifestSha256 ?? loadedRev?.manifest_sha256
          const diffSource = item.diffSource ?? loadedRev?.diff_source
          const files = item.files ?? loadedRev?.files
          const clean = item.sourceFilesClean ?? loadedRev?.source_control?.source_files_clean
          return (
            <>
              <dl className="inspector-facts">
                <div><dt>Manifest</dt><dd><code className="hash-mono">{manifest ?? '—'}</code></dd></div>
                <div><dt>Diff 来源</dt><dd><code>{diffSource ?? '—'}</code></dd></div>
                {clean !== undefined && (
                  <div>
                    <dt>源码锚点</dt>
                    <dd>
                      <span className={`status-pill ${clean ? 'ok' : 'warn'}`}>
                        {clean ? '干净快照' : '存在未提交改动'}
                      </span>
                    </dd>
                  </div>
                )}
                {files && <div><dt>文件数</dt><dd className="tabular-nums">{files.length}</dd></div>}
              </dl>
              {revLoading && <div className="inspector-muted">正在读取代码修订差异…</div>}
              {revError && <div className="inspector-alert danger">{revError}</div>}
              {!revLoading && !revError && (
                <div className="inspector-diff">
                  {diff == null
                    ? <div className="inspector-muted">该 revision 无可验证 diff。</div>
                    : diff === ''
                      ? <div className="inspector-muted">零差异快照。</div>
                      : renderDiffLines(diff)}
                </div>
              )}
            </>
          )
        })()}

        {item.kind === 'diag' && (
          <>
            <div className="inspector-alert warn">
              DIAG-* 仅用于开发集误差归因，不能替代 OBS-* 支撑科学数值主张。
            </div>
            <dl className="inspector-facts">
              <div><dt>划分</dt><dd><code>{item.sourceSplit ?? 'dev_diag'}</code></dd></div>
              {item.hypothesisId && (
                <div>
                  <dt>关联假设</dt>
                  <dd><code>{item.hypothesisId}{item.hypothesisVersion != null ? ` v${item.hypothesisVersion}` : ''}</code></dd>
                </div>
              )}
            </dl>
            {item.executionFailure && (
              <div className="inspector-alert danger">
                <strong>{item.executionFailure.error_type}</strong> · {item.executionFailure.stage}
                <div>{item.executionFailure.reason}</div>
              </div>
            )}
            {item.residualQuantiles && (
              <div className="inspector-section">
                <div className="inspector-section-title">残差分布分位数</div>
                <div className="inspector-quantile-grid">
                  {Object.entries(item.residualQuantiles)
                    .filter(([, value]) => typeof value === 'number')
                    .map(([key, value]) => (
                      <div key={key} className="inspector-quantile-cell">
                        <span>{key}</span>
                        <strong className="tabular-nums">{Number(value).toPrecision(4)}</strong>
                      </div>
                    ))}
                </div>
              </div>
            )}
            {item.raw != null && (
              <details className="inspector-fold">
                <summary>原始诊断 JSON</summary>
                <pre className="inspector-pre">{JSON.stringify(item.raw, null, 2)}</pre>
              </details>
            )}
          </>
        )}

        {(item.kind === 'citation' || item.kind === 'ft') && (
          <>
            <div className="inspector-section">
              <div className="inspector-section-title">
                <WorkbenchIcon kind="quote" /> 原文高亮摘录
              </div>
              <blockquote className="inspector-quote">
                {item.quote ?? item.excerpt ?? '未附带原文摘录。'}
              </blockquote>
            </div>
            <dl className="inspector-facts">
              {item.paperId && <div><dt>论文 ID</dt><dd><code>{item.paperId}</code></dd></div>}
              {item.source && <div><dt>来源</dt><dd>{item.source}</dd></div>}
              {(item.page != null || item.charStart != null) && (
                <div>
                  <dt>定位偏移</dt>
                  <dd className="tabular-nums">
                    {item.page != null ? `p.${item.page}` : ''}
                    {item.page != null && item.charStart != null ? ' · ' : ''}
                    {item.charStart != null ? `chars ${item.charStart}–${item.charEnd ?? '?'}` : ''}
                  </dd>
                </div>
              )}
              {item.spanSha256 && (
                <div><dt>Span SHA-256</dt><dd><code className="hash-mono">{item.spanSha256}</code></dd></div>
              )}
              {item.verifiedFulltext !== undefined && (
                <div>
                  <dt>全文核验</dt>
                  <dd>
                    <span className={`status-pill ${item.verifiedFulltext ? 'ok' : 'neutral'}`}>
                      {item.verifiedFulltext ? '已全文定位' : '仅摘要索引'}
                    </span>
                  </dd>
                </div>
              )}
            </dl>
          </>
        )}

        {item.kind === 'claim' && (
          <>
            <div className="inspector-pills">
              {item.liveness && <span className={`status-pill ${item.liveness === 'valid' ? 'ok' : item.liveness.startsWith('invalidated') || item.liveness === 'integrity_locked' ? 'bad' : 'warn'}`}>{item.liveness}</span>}
              {item.scientificStatus && <span className="status-pill neutral">{item.scientificStatus}</span>}
            </div>
            {item.compiledSentence && (
              <p className="inspector-prose">{item.compiledSentence}</p>
            )}
            <dl className="inspector-facts">
              {item.effectDisplay && <div><dt>效应量</dt><dd className="tabular-nums"><code>{item.effectDisplay}</code></dd></div>}
              {item.ci95 && <div><dt>95% CI</dt><dd className="tabular-nums"><code>[{item.ci95.join(', ')}]</code></dd></div>}
              {item.scope && <div><dt>适用范围</dt><dd>{item.scope}</dd></div>}
            </dl>
            {item.observationRefs && item.observationRefs.length > 0 && (
              <div className="inspector-section">
                <div className="inspector-section-title">绑定观测</div>
                <div className="inspector-chip-row">
                  {item.observationRefs.map((obsId) => (
                    <button
                      key={obsId}
                      type="button"
                      className="ev-chip"
                      onClick={() => onSelectItem?.({ kind: 'obs', id: obsId })}
                    >
                      OBS <code>{obsId}</code>
                    </button>
                  ))}
                </div>
              </div>
            )}
            {item.limitations && item.limitations.length > 0 && (
              <div className="inspector-section">
                <div className="inspector-section-title">局限与边界</div>
                <ul className="inspector-list">
                  {item.limitations.map((lim, idx) => <li key={idx}>{lim}</li>)}
                </ul>
              </div>
            )}
          </>
        )}

        {item.kind === 'mechanism' && (
          <>
            <div className="inspector-pills">
              {item.nodeRole && <span className="status-pill neutral">{item.nodeRole}</span>}
              {item.verdictStatus && (
                <span className={`status-pill ${item.verdictStatus === 'corroborated' || item.verdictStatus === 'supported' ? 'ok' : item.verdictStatus === 'refuted' ? 'bad' : 'warn'}`}>
                  {item.verdictStatus}
                </span>
              )}
            </div>
            {item.description && <p className="inspector-prose">{item.description}</p>}
            <dl className="inspector-facts">
              {item.verdictSha256 && <div><dt>Verdict SHA-256</dt><dd><code className="hash-mono">{item.verdictSha256}</code></dd></div>}
            </dl>
            {item.testResults && item.testResults.length > 0 && (
              <div className="inspector-section">
                <div className="inspector-section-title">干预鉴别测试</div>
                <pre className="inspector-pre">{JSON.stringify(item.testResults, null, 2)}</pre>
              </div>
            )}
          </>
        )}

        {item.kind === 'paper' && (
          <>
            <div className="inspector-pills">
              {item.format && <span className="status-pill neutral">{item.format.toUpperCase()}</span>}
              {item.verificationOk !== undefined && (
                <span className={`status-pill ${item.verificationOk ? 'ok' : 'bad'}`}>
                  {item.verificationOk ? '离线验真通过' : '验真失败'}
                </span>
              )}
              {item.peerReviewDecision && <span className="status-pill neutral">{item.peerReviewDecision}</span>}
            </div>
            <dl className="inspector-facts">
              {item.manifestSha256 && <div><dt>Manifest SHA-256</dt><dd><code className="hash-mono">{item.manifestSha256}</code></dd></div>}
              {item.verificationSummary && <div><dt>验真摘要</dt><dd>{item.verificationSummary}</dd></div>}
            </dl>
            {item.content != null && (
              <pre className="inspector-pre">{item.content}</pre>
            )}
          </>
        )}

        {item.kind === 'swarm_envelope' && (
          <>
            <div className="inspector-pills">
              {item.round != null && <span className="status-pill neutral tabular-nums">Round {item.round}</span>}
              {item.role && <span className="status-pill neutral">{item.role}</span>}
              {item.blocking && <span className="status-pill bad">Blocking Skeptic</span>}
              {item.stance && <span className="status-pill neutral">{item.stance}</span>}
            </div>
            {item.content && <p className="inspector-prose">{item.content}</p>}
            <dl className="inspector-facts">
              {item.envelopeSha256 && <div><dt>Envelope SHA-256</dt><dd><code className="hash-mono">{item.envelopeSha256}</code></dd></div>}
              {item.parentSha256 && <div><dt>Parent Hash</dt><dd><code className="hash-mono">{item.parentSha256}</code></dd></div>}
            </dl>
          </>
        )}

        {item.raw != null && item.kind !== 'diag' && (
          <details className="inspector-fold">
            <summary>原始结构化数据</summary>
            <pre className="inspector-pre">{JSON.stringify(item.raw, null, 2)}</pre>
          </details>
        )}
      </div>
    </aside>
  )
}
