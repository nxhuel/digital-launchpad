import { createFileRoute } from '@tanstack/react-router'
import { useEffect, useRef, useState } from 'react'
import { toast } from 'sonner'
import { apiDownload, apiFetch, apiUploadForm, clearTokens } from '../../lib/api'
import { CloudUpload, Download, Trash2, Upload, RefreshCw, Database, AlertTriangle, CheckCircle2 } from 'lucide-react'

export const Route = createFileRoute('/(panel)/backup')({
  component: BackupPage,
})

interface Summary {
  dialect: string
  tables: { name: string; rows: number }[]
  total_rows: number
  uploads: { files: number; bytes: number }
  deployed_cards: { files: number; bytes: number }
  pending_local_refs: number
  pending_cards: number
  cloudinary_enabled: boolean
}

interface MigrateResult {
  migrated: number
  cards_migrated: number
  cards_missing: string[]
  remaining: number
  missing: string[]
  errors: string[]
}

const WIPE_CONFIRM = 'BORRAR TODO'
const RESTORE_CONFIRM = 'RESTAURAR'

const TABLE_LABELS: Record<string, string> = {
  users: 'Usuarios',
  services: 'Servicios',
  projects: 'Proyectos',
  messages: 'Mensajes',
  attachments: 'Archivos adjuntos',
  delivery_records: 'Entregas',
  payments: 'Pagos',
  notifications: 'Notificaciones',
  digital_cards: 'Pedidos de tarjetas',
  card_messages: 'Mensajes de tarjetas',
  card_categories: 'Categorías de tarjetas',
  card_designs: 'Diseños de tarjetas',
  finance_entries: 'Movimientos de finanzas',
  form_questions: 'Preguntas del formulario',
  portfolio_items: 'Portfolio',
  monthly_expenses: 'Gastos mensuales',
  auth_codes: 'Códigos de verificación',
  deployed_cards: 'Tarjetas desplegadas',
  card_submissions: 'Respuestas de invitados',
}

function fmtBytes(n: number) {
  if (n < 1024) return `${n} B`
  if (n < 1024 * 1024) return `${(n / 1024).toFixed(1)} KB`
  return `${(n / 1024 / 1024).toFixed(1)} MB`
}

function BackupPage() {
  const [summary, setSummary] = useState<Summary | null>(null)
  const [loading, setLoading] = useState(true)
  const [busy, setBusy] = useState<string | null>(null)

  const [includeFiles, setIncludeFiles] = useState(true)
  const [migrateLog, setMigrateLog] = useState<string | null>(null)
  const [missing, setMissing] = useState<string[]>([])

  const [wipeText, setWipeText] = useState('')
  const [wipeFiles, setWipeFiles] = useState(false)

  const [restoreFile, setRestoreFile] = useState<File | null>(null)
  const [restoreText, setRestoreText] = useState('')
  const fileRef = useRef<HTMLInputElement>(null)

  const load = async () => {
    setLoading(true)
    try {
      setSummary(await apiFetch<Summary>('/admin/backup/summary'))
    } catch (e) {
      toast.error((e as Error).message)
    } finally {
      setLoading(false)
    }
  }

  useEffect(() => { load() }, [])

  const handleExport = async () => {
    setBusy('export')
    try {
      const blob = await apiDownload(`/admin/backup/export?include_files=${includeFiles}`)
      const stamp = new Date().toISOString().slice(0, 16).replace(/[-:T]/g, '').replace(/^(\d{8})/, '$1-')
      const url = URL.createObjectURL(blob)
      const a = document.createElement('a')
      a.href = url
      a.download = `clik-backup-${stamp}.zip`
      document.body.appendChild(a)
      a.click()
      a.remove()
      URL.revokeObjectURL(url)
      toast.success(`Backup descargado (${fmtBytes(blob.size)})`)
    } catch (e) {
      toast.error((e as Error).message)
    } finally {
      setBusy(null)
    }
  }

  const handleMigrate = async () => {
    setBusy('migrate')
    setMissing([])
    let total = 0
    let cards = 0
    try {
      // Se procesa por lotes para no pasar el timeout del servidor
      for (let i = 0; i < 500; i++) {
        const r = await apiFetch<MigrateResult>('/admin/backup/migrate-cloudinary?limit=20', { method: 'POST' })
        total += r.migrated
        cards += r.cards_migrated
        setMissing([...r.missing, ...r.cards_missing.map(s => `tarjeta: ${s}`)])
        setMigrateLog(`Subidos ${total} archivos y ${cards} tarjetas · faltan ${r.remaining}`)
        if (r.errors.length) {
          toast.error(`Errores al subir: ${r.errors.slice(0, 2).join(' | ')}`)
          break
        }
        if (r.remaining === 0 || r.migrated + r.cards_migrated === 0) break
      }
      toast.success(`Migración terminada: ${total} archivos y ${cards} tarjetas en Cloudinary`)
    } catch (e) {
      toast.error((e as Error).message)
    } finally {
      setBusy(null)
      load()
    }
  }

  const handleWipe = async () => {
    setBusy('wipe')
    try {
      await apiFetch('/admin/backup/wipe', {
        method: 'POST',
        body: JSON.stringify({ confirm: wipeText, delete_local_files: wipeFiles }),
      })
      toast.success('Sistema limpio. Solo quedó tu usuario admin.')
      setWipeText('')
      load()
    } catch (e) {
      toast.error((e as Error).message)
    } finally {
      setBusy(null)
    }
  }

  const handleRestore = async () => {
    if (!restoreFile) return
    setBusy('restore')
    try {
      const form = new FormData()
      form.append('file', restoreFile)
      const r = await apiUploadForm<{ total_rows: number; backup_created_at: string; files_to_cloudinary: number; files_to_disk: number }>(
        `/admin/backup/restore?confirm=${encodeURIComponent(restoreText)}`,
        form,
      )
      toast.success(`Backup restaurado: ${r.total_rows} registros. Volvé a iniciar sesión.`)
      // Los usuarios se reemplazaron por los del backup: hay que loguearse de nuevo
      setTimeout(() => {
        clearTokens()
        window.location.href = '/login'
      }, 2500)
    } catch (e) {
      toast.error((e as Error).message)
      setBusy(null)
    }
  }

  return (
    <div className="max-w-4xl mx-auto space-y-6">
      <div className="flex items-center justify-between">
        <div>
          <h1 className="page-title">Respaldo y migración</h1>
          <p className="page-subtitle">Backup completo de la base de datos, limpieza y restauración.</p>
        </div>
        <button onClick={load} className="btn-outline flex items-center gap-2 disabled:opacity-50" disabled={loading}>
          <RefreshCw className={`w-4 h-4 ${loading ? 'animate-spin' : ''}`} /> Actualizar
        </button>
      </div>

      {/* Estado */}
      <div className="panel-card space-y-4">
        <div className="flex items-center gap-2">
          <Database className="w-5 h-5 text-violet-600" />
          <h2 className="font-semibold text-slate-900">Estado actual</h2>
          {summary && <span className="text-xs text-slate-500">({summary.dialect})</span>}
        </div>
        {!summary ? (
          <p className="text-sm text-slate-400">{loading ? 'Cargando...' : 'Sin datos'}</p>
        ) : (
          <>
            <div className="grid grid-cols-2 sm:grid-cols-4 gap-3">
              <Stat label="Registros totales" value={summary.total_rows.toLocaleString('es-AR')} />
              <Stat label="Archivos locales" value={`${summary.uploads.files} · ${fmtBytes(summary.uploads.bytes)}`} />
              <Stat label="Tarjetas en disco" value={`${summary.deployed_cards.files} arch. · ${fmtBytes(summary.deployed_cards.bytes)}`} />
              <Stat
                label="Sin migrar a Cloudinary"
                value={`${summary.pending_local_refs} arch. · ${summary.pending_cards} tarj.`}
                tone={summary.pending_local_refs + summary.pending_cards > 0 ? 'warn' : 'ok'}
              />
            </div>
            <details className="text-sm">
              <summary className="cursor-pointer text-slate-600">Ver registros por tabla</summary>
              <div className="grid grid-cols-1 sm:grid-cols-2 gap-x-6 mt-2">
                {summary.tables.map(t => (
                  <div key={t.name} className="flex justify-between py-1 border-b border-slate-100">
                    <span className="text-slate-600">{TABLE_LABELS[t.name] || t.name}</span>
                    <span className="font-mono text-slate-900">{t.rows}</span>
                  </div>
                ))}
              </div>
            </details>
          </>
        )}
      </div>

      {/* Cloudinary */}
      <div className="panel-card space-y-3">
        <div className="flex items-center gap-2">
          <CloudUpload className="w-5 h-5 text-violet-600" />
          <h2 className="font-semibold text-slate-900">1. Migrar archivos a Cloudinary</h2>
        </div>
        <p className="text-sm text-slate-600">
          Sube a Cloudinary las imágenes, documentos y tarjetas desplegadas que hoy están en el disco de este servidor y actualiza la base.
          Hacelo en el servidor viejo <b>antes</b> de descargar el backup. Lo que se suba de ahora en más ya va directo a Cloudinary.
        </p>
        {summary && !summary.cloudinary_enabled && (
          <p className="text-sm text-amber-700 bg-amber-50 rounded-lg p-2">
            Cloudinary no está configurado en este servidor (CLOUDINARY_CLOUD_NAME / API_KEY / API_SECRET).
          </p>
        )}
        <div className="flex items-center gap-3 flex-wrap">
          <button
            onClick={handleMigrate}
            className="btn-primary flex items-center gap-2 disabled:opacity-50 disabled:cursor-not-allowed"
            disabled={!!busy || !summary?.cloudinary_enabled || summary.pending_local_refs + summary.pending_cards === 0}
          >
            <CloudUpload className="w-4 h-4" /> {busy === 'migrate' ? 'Migrando...' : 'Migrar a Cloudinary'}
          </button>
          {summary && summary.pending_local_refs + summary.pending_cards === 0 && (
            <span className="text-sm text-emerald-700 flex items-center gap-1"><CheckCircle2 className="w-4 h-4" /> Todo migrado</span>
          )}
          {migrateLog && <span className="text-sm text-slate-600">{migrateLog}</span>}
        </div>
        {missing.length > 0 && (
          <details className="text-sm text-amber-700">
            <summary className="cursor-pointer">{missing.length} archivos referenciados no existen en el disco de este servidor</summary>
            <ul className="mt-1 font-mono text-xs max-h-40 overflow-y-auto">
              {missing.map(m => <li key={m}>{m}</li>)}
            </ul>
          </details>
        )}
      </div>

      {/* Exportar */}
      <div className="panel-card space-y-3">
        <div className="flex items-center gap-2">
          <Download className="w-5 h-5 text-violet-600" />
          <h2 className="font-semibold text-slate-900">2. Descargar backup (.zip)</h2>
        </div>
        <p className="text-sm text-slate-600">Todas las tablas en JSON + (opcional) los archivos locales y las tarjetas desplegadas.</p>
        <label className="flex items-center gap-2 text-sm text-slate-700">
          <input type="checkbox" checked={includeFiles} onChange={e => setIncludeFiles(e.target.checked)} />
          Incluir archivos locales (uploads y tarjetas desplegadas)
        </label>
        <button onClick={handleExport} className="btn-primary flex items-center gap-2 disabled:opacity-50 disabled:cursor-not-allowed" disabled={!!busy}>
          <Download className="w-4 h-4" /> {busy === 'export' ? 'Generando...' : 'Descargar backup'}
        </button>
      </div>

      {/* Limpiar */}
      <div className="panel-card space-y-3 border-red-200">
        <div className="flex items-center gap-2">
          <Trash2 className="w-5 h-5 text-red-600" />
          <h2 className="font-semibold text-slate-900">3. Limpiar sistema</h2>
        </div>
        <p className="text-sm text-slate-600">
          Borra <b>todos</b> los datos de la base para que al restaurar no se dupliquen. Solo se conserva tu usuario admin.
          Los archivos de Cloudinary no se tocan. <b>No se puede deshacer</b>: descargá un backup antes.
        </p>
        <label className="flex items-center gap-2 text-sm text-slate-700">
          <input type="checkbox" checked={wipeFiles} onChange={e => setWipeFiles(e.target.checked)} />
          También borrar archivos locales del servidor (uploads y tarjetas desplegadas)
        </label>
        <div className="flex gap-2 flex-wrap">
          <input
            value={wipeText}
            onChange={e => setWipeText(e.target.value)}
            className="panel-input max-w-xs"
            placeholder={`Escribí ${WIPE_CONFIRM}`}
          />
          <button
            onClick={handleWipe}
            className="btn-primary flex items-center gap-2 disabled:opacity-50 disabled:cursor-not-allowed !bg-red-600 hover:!bg-red-700"
            disabled={!!busy || wipeText !== WIPE_CONFIRM}
          >
            <Trash2 className="w-4 h-4" /> {busy === 'wipe' ? 'Limpiando...' : 'Limpiar sistema'}
          </button>
        </div>
      </div>

      {/* Restaurar */}
      <div className="panel-card space-y-3">
        <div className="flex items-center gap-2">
          <Upload className="w-5 h-5 text-violet-600" />
          <h2 className="font-semibold text-slate-900">4. Restaurar backup</h2>
        </div>
        <p className="text-sm text-slate-600">
          Reemplaza todos los datos por los del .zip (el sistema queda igual que al momento del backup). Si algo falla no se modifica nada.
          Si el zip trae archivos y Cloudinary está configurado, se suben a Cloudinary. Al terminar vas a tener que iniciar sesión de nuevo.
        </p>
        <div className="flex items-center gap-2 flex-wrap">
          <input ref={fileRef} type="file" accept=".zip,application/zip" className="hidden"
            onChange={e => setRestoreFile(e.target.files?.[0] || null)} />
          <button onClick={() => fileRef.current?.click()} className="btn-outline flex items-center gap-2 disabled:opacity-50" disabled={!!busy}>
            <Upload className="w-4 h-4" /> {restoreFile ? 'Cambiar archivo' : 'Elegir .zip'}
          </button>
          {restoreFile && <span className="text-sm text-slate-700">{restoreFile.name} · {fmtBytes(restoreFile.size)}</span>}
        </div>
        {restoreFile && (
          <div className="flex gap-2 flex-wrap items-center">
            <input
              value={restoreText}
              onChange={e => setRestoreText(e.target.value)}
              className="panel-input max-w-xs"
              placeholder={`Escribí ${RESTORE_CONFIRM}`}
            />
            <button
              onClick={handleRestore}
              className="btn-primary flex items-center gap-2 disabled:opacity-50 disabled:cursor-not-allowed"
              disabled={!!busy || restoreText !== RESTORE_CONFIRM}
            >
              <Upload className="w-4 h-4" /> {busy === 'restore' ? 'Restaurando...' : 'Restaurar'}
            </button>
            <span className="text-xs text-slate-500 flex items-center gap-1">
              <AlertTriangle className="w-3.5 h-3.5" /> Reemplaza todo lo que hay ahora
            </span>
          </div>
        )}
      </div>
    </div>
  )
}

function Stat({ label, value, tone }: { label: string; value: string; tone?: 'ok' | 'warn' }) {
  const color = tone === 'warn' ? 'text-amber-600' : tone === 'ok' ? 'text-emerald-600' : 'text-slate-900'
  return (
    <div className="rounded-xl bg-slate-50 p-3">
      <div className="text-xs text-slate-500">{label}</div>
      <div className={`text-lg font-semibold ${color}`}>{value}</div>
    </div>
  )
}
