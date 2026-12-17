import { useContext, useEffect, useMemo, useRef, useState } from 'react'
import { AlertTriangle, Download, FileText, Loader2, PauseCircle, RefreshCw } from 'lucide-react'
import { Botao, CampoBusca, EstadoVazio, Esqueleto, MONO, Segmentado, Selo } from '../ds'
import { baixarCsv, br, diaCurto, isoLocal, periodoPreset } from '../periodo'
import { dataHoraCurta, normalizar, pausaDoPortal, uniaoMinutos } from '../pausas'
import { MarcaContext } from '../marca'
import { Colunas, Kpi, Ranking, Secao, Tabela, gradeDupla, gradeKpi } from './DesempenhoView'

// Relatório do que foi pausado/despausado na loja num período, a partir da tabela `pausas`
// (GET /api/pausas/relatorio): cada linha é uma pausa, com quem pausou, por quê, quando voltou e
// quem reativou. Pausas feitas no portal do iFood/99 entram com o horário em que o painel as
// DETECTOU (a plataforma não informa a hora real nem o autor).

const MAX_LINHAS_TELA = 300
const n0 = (v) => Number(v || 0).toLocaleString('pt-BR')

function duracao(min) {
  if (min == null) return '—'
  const m = Math.max(0, Math.round(min))
  if (m < 60) return `${m} min`
  const h = Math.floor(m / 60)
  if (h < 24) return `${h}h${String(m % 60).padStart(2, '0')}`
  return `${Math.floor(h / 24)}d ${h % 24}h`
}

// Meia-noite local de 'AAAA-MM-DD' (+ dias).
function meiaNoite(iso, maisDias = 0) {
  const [a, m, d] = iso.split('-').map(Number)
  return new Date(a, m - 1, d + maisDias)
}

function comoVoltou(p) {
  if (!p.encerrada_em) return 'Ainda pausado'
  if (p.encerrada_por === 'automático') return 'Automático (fim do prazo)'
  if (/^portal do /i.test(p.encerrada_por || '')) return 'Reativado no portal'
  return 'Reativado pelo painel'
}

// Agrupa por chave: `valor` = nº de pausas; `minutos` = tempo (sem dupla contagem) em que o grupo
// teve algo fora do cardápio dentro do período.
const contar = (lista, chave) => {
  const mapa = new Map()
  for (const x of lista) {
    const k = chave(x)
    const atual = mapa.get(k) || { chave: k, rotulo: k, valor: 0, lista: [] }
    atual.valor += 1
    atual.lista.push(x)
    mapa.set(k, atual)
  }
  return [...mapa.values()]
    .map(({ lista: l, ...r }) => ({ ...r, minutos: uniaoMinutos(l) }))
    .sort((a, b) => b.valor - a.valor || b.minutos - a.minutos)
}

export function RelatorioPausasView({ apiFetch, notificar, lojaAtual }) {
  const [preset, setPreset] = useState('7d')
  const [periodo, setPeriodo] = useState(() => periodoPreset('7d'))
  const [origem, setOrigem] = useState('todas')
  const [busca, setBusca] = useState('')
  const [pausas, setPausas] = useState([])
  const [erro, setErro] = useState('')
  const [carregando, setCarregando] = useState(true)
  const [gerandoPdf, setGerandoPdf] = useState(false)
  const { marca } = useContext(MarcaContext)
  const apiFetchRef = useRef(apiFetch)
  apiFetchRef.current = apiFetch

  const de = meiaNoite(periodo.inicio)
  const ate = meiaNoite(periodo.fim, 1)

  async function carregar() {
    setCarregando(true)
    setErro('')
    try {
      const qs = `?de=${encodeURIComponent(de.toISOString())}&ate=${encodeURIComponent(ate.toISOString())}`
      const r = await apiFetchRef.current(`/pausas/relatorio${qs}`)
      if (r && r.disponivel === false) throw new Error('O histórico de pausas não está disponível (banco sem a tabela de pausas).')
      setPausas(r?.pausas || [])
    } catch (e) {
      setErro(e.message)
      notificar?.('erro', e.message)
    } finally {
      setCarregando(false)
    }
  }

  useEffect(() => {
    carregar()
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [periodo.inicio, periodo.fim, lojaAtual?.merchant_id])

  // Enriquecidas: duração total e minutos que caíram dentro do período (pra somar tempo fora do ar).
  const todas = useMemo(() => {
    const agora = Date.now()
    return pausas.map((p) => {
      const ini = new Date(p.pausado_em).getTime()
      const fim = p.encerrada_em ? new Date(p.encerrada_em).getTime() : agora
      const iniP = Math.max(ini, de.getTime())
      const fimP = Math.min(fim, ate.getTime(), agora)
      const minNoPeriodo = Math.max(0, (fimP - iniP) / 60000)
      return {
        ...p,
        portal: pausaDoPortal(p),
        minTotal: (fim - ini) / 60000,
        minNoPeriodo,
        iniP,
        fimP,
        iniciouNoPeriodo: ini >= de.getTime() && ini < ate.getTime(),
        voltouNoPeriodo: !!p.encerrada_em && fim >= de.getTime() && fim < ate.getTime(),
      }
    })
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [pausas])

  const termos = normalizar(busca).split(/\s+/).filter(Boolean)
  const filtradas = todas.filter((p) => {
    if (origem === 'painel' && p.portal) return false
    if (origem === 'portal' && !p.portal) return false
    if (!termos.length) return true
    const alvo = normalizar(`${p.nome || ''} ${p.codigo_pdv || ''} ${p.pausado_por || ''} ${p.motivo || ''}`)
    return termos.every((t) => alvo.includes(t))
  })

  const iniciadas = filtradas.filter((p) => p.iniciouNoPeriodo)
  const reativadas = filtradas.filter((p) => p.voltouNoPeriodo)
  const ativas = filtradas.filter((p) => !p.encerrada_em)
  const minutosFora = uniaoMinutos(filtradas) // tempo real com algum item fora
  const somaItemAItem = filtradas.reduce((s, p) => s + p.minNoPeriodo, 0)
  const nomeItem = (p) => `${p.nome || p.alvo_id}${p.tipo === 'opcao' ? ' (complemento)' : ''}`
  const itensDistintos = new Set(filtradas.map((p) => `${p.tipo}:${p.alvo_id}`)).size

  const dias = []
  for (let d = meiaNoite(periodo.inicio); d < ate; d = new Date(d.getFullYear(), d.getMonth(), d.getDate() + 1)) {
    dias.push({ dia: isoLocal(d), pausas: 0, reativacoes: 0 })
  }
  const porDia = new Map(dias.map((d) => [d.dia, d]))
  for (const p of iniciadas) {
    const d = porDia.get(isoLocal(new Date(p.pausado_em)))
    if (d) d.pausas += 1
  }
  for (const p of reativadas) {
    const d = porDia.get(isoLocal(new Date(p.encerrada_em)))
    if (d) d.reativacoes += 1
  }

  const rankItens = contar(filtradas, nomeItem).slice(0, 10).map((l) => ({ ...l, extra: duracao(l.minutos) }))
  const rankTempo = contar(filtradas, nomeItem)
    .sort((a, b) => b.minutos - a.minutos)
    .slice(0, 10)
    .map((l) => ({ ...l, valor: l.minutos }))
  const rankQuem = contar(filtradas, (p) => p.pausado_por || 'Desconhecido').slice(0, 8)
  const rankMotivo = contar(filtradas, (p) => (p.motivo || '').trim() || 'Sem motivo informado').slice(0, 8)
  const rankVolta = contar(filtradas, comoVoltou)

  const rotuloPeriodo = periodo.inicio === periodo.fim ? br(periodo.inicio) : `${br(periodo.inicio)} a ${br(periodo.fim)}`
  const temFiltro = origem !== 'todas' || termos.length > 0

  function exportar() {
    baixarCsv(`pausas_${lojaAtual?.nome || 'loja'}_${periodo.inicio}_${periodo.fim}.csv`.replace(/[^\w.-]+/g, '_'), [
      ['Item', 'Tipo', 'Código PDV', 'Pausado em', 'Pausado por', 'Origem', 'Motivo', 'Prazo (volta em)', 'Reativado em', 'Reativado por', 'Duração (min)', 'Minutos no período', 'Situação'],
      ...filtradas.map((p) => [
        p.nome || p.alvo_id,
        p.tipo === 'opcao' ? 'Complemento' : 'Item',
        p.codigo_pdv || '',
        new Date(p.pausado_em).toLocaleString('pt-BR'),
        p.pausado_por || '',
        p.portal ? 'Fora do painel (detectado)' : 'Painel',
        p.motivo || '',
        p.volta_em ? new Date(p.volta_em).toLocaleString('pt-BR') : '',
        p.encerrada_em ? new Date(p.encerrada_em).toLocaleString('pt-BR') : '',
        p.encerrada_por || '',
        Math.round(p.minTotal),
        Math.round(p.minNoPeriodo),
        comoVoltou(p),
      ]),
    ])
  }

  async function exportarPdf() {
    setGerandoPdf(true)
    try {
      const { gerarPdfPausas } = await import('./relatorioPausasPdf')
      const filtros = []
      if (origem === 'painel') filtros.push('só pausas pelo painel')
      if (origem === 'portal') filtros.push('só pausas fora do painel')
      if (busca.trim()) filtros.push(`busca "${busca.trim()}"`)
      await gerarPdfPausas({
        loja: lojaAtual?.nome || 'Loja',
        marca,
        rotuloPeriodo: periodo.inicio === periodo.fim ? new Date(de).toLocaleDateString('pt-BR') : `${de.toLocaleDateString('pt-BR')} a ${meiaNoite(periodo.fim).toLocaleDateString('pt-BR')}`,
        inicio: periodo.inicio,
        fim: periodo.fim,
        filtros,
        kpis: {
          pausas: iniciadas.length,
          itens: itensDistintos,
          reativacoes: reativadas.length,
          automaticas: reativadas.filter((p) => p.encerrada_por === 'automático').length,
          tempoFora: minutosFora,
          somaItemAItem,
          ativas: ativas.length,
        },
        dias,
        rankings: { itens: rankItens, tempo: rankTempo, quem: rankQuem, motivos: rankMotivo, volta: rankVolta },
        pausas: filtradas,
        duracao,
        comoVoltou,
      })
    } catch (e) {
      notificar?.('erro', `Não consegui gerar o PDF: ${e.message}`)
    } finally {
      setGerandoPdf(false)
    }
  }

  const colunas = [
    {
      k: 'item',
      t: 'Item',
      f: (p) => (
        <div style={{ minWidth: 180 }}>
          <div style={{ fontWeight: 600 }}>{p.nome || p.alvo_id}</div>
          <div style={{ fontSize: 12.5, color: 'var(--t3)' }}>
            {p.tipo === 'opcao' ? 'Complemento' : 'Item'}
            {p.codigo_pdv ? <span style={{ fontFamily: MONO }}> · PDV {p.codigo_pdv}</span> : null}
          </div>
        </div>
      ),
    },
    {
      k: 'pausa',
      t: 'Pausado',
      f: (p) => (
        <div style={{ whiteSpace: 'nowrap' }}>
          <span style={{ fontFamily: MONO }}>{dataHoraCurta(p.pausado_em)}</span>
          <div style={{ fontSize: 12.5, color: 'var(--t3)' }}>{p.portal ? `${p.pausado_por} · detectado` : p.pausado_por || '—'}</div>
        </div>
      ),
    },
    { k: 'motivo', t: 'Motivo', f: (p) => <span style={{ color: p.motivo ? 'var(--t1)' : 'var(--t3)' }}>{p.motivo || '—'}</span> },
    {
      k: 'volta',
      t: 'Reativado',
      f: (p) =>
        p.encerrada_em ? (
          <div style={{ whiteSpace: 'nowrap' }}>
            <span style={{ fontFamily: MONO }}>{dataHoraCurta(p.encerrada_em)}</span>
            <div style={{ fontSize: 12.5, color: 'var(--t3)' }}>{p.encerrada_por || '—'}</div>
          </div>
        ) : (
          <Selo tipo="warn" ponto>
            Pausado{p.volta_em ? ` · volta ${dataHoraCurta(p.volta_em)}` : ''}
          </Selo>
        ),
    },
    { k: 'dur', t: 'Duração', num: true, f: (p) => duracao(p.minTotal) },
  ]

  return (
    <div style={{ display: 'flex', flexDirection: 'column', gap: 16 }}>
      <div style={{ display: 'flex', alignItems: 'center', gap: 12, flexWrap: 'wrap' }}>
        <Segmentado
          rotulo="Período"
          valor={preset}
          altura={34}
          onChange={(v) => {
            setPreset(v)
            if (v !== 'custom') setPeriodo(periodoPreset(v))
          }}
          opcoes={[
            { valor: 'hoje', rotulo: 'Hoje' },
            { valor: '7d', rotulo: '7 dias' },
            { valor: '30d', rotulo: '30 dias' },
            { valor: 'mes', rotulo: 'Este mês' },
            { valor: 'custom', rotulo: 'Personalizado' },
          ]}
        />
        {preset === 'custom' && (
          <div style={{ display: 'flex', alignItems: 'center', gap: 8 }}>
            <input id="rel-pausas-inicio" type="date" value={periodo.inicio} max={periodo.fim} onChange={(e) => e.target.value && setPeriodo((p) => ({ ...p, inicio: e.target.value }))} className="ds-input" style={{ width: 'auto', height: 40, background: 'var(--card)' }} aria-label="Data inicial" />
            <span style={{ color: 'var(--t3)' }}>até</span>
            <input id="rel-pausas-fim" type="date" value={periodo.fim} min={periodo.inicio} onChange={(e) => e.target.value && setPeriodo((p) => ({ ...p, fim: e.target.value }))} className="ds-input" style={{ width: 'auto', height: 40, background: 'var(--card)' }} aria-label="Data final" />
          </div>
        )}
        <span style={{ fontSize: 13.5, color: 'var(--t2)' }}>
          {rotuloPeriodo} · {lojaAtual?.nome || 'esta loja'}
        </span>
        <span style={{ flex: 1 }} />
        <Botao variante="secundario" onClick={carregar} disabled={carregando}>
          <RefreshCw size={16} /> Atualizar
        </Botao>
        <Botao variante="secundario" onClick={exportar} disabled={carregando || !filtradas.length}>
          <Download size={16} /> Exportar CSV
        </Botao>
        <Botao variante="primario" onClick={exportarPdf} disabled={carregando || gerandoPdf || !!erro}>
          {gerandoPdf ? <Loader2 size={16} className="animate-spin" /> : <FileText size={16} />} {gerandoPdf ? 'Gerando PDF…' : 'Exportar PDF'}
        </Botao>
      </div>

      <div style={{ display: 'flex', alignItems: 'center', gap: 12, flexWrap: 'wrap' }}>
        <Segmentado
          rotulo="Origem da pausa"
          valor={origem}
          onChange={setOrigem}
          opcoes={[
            { valor: 'todas', rotulo: 'Todas', contagem: todas.length },
            { valor: 'painel', rotulo: 'Pelo painel', contagem: todas.filter((p) => !p.portal).length },
            { valor: 'portal', rotulo: 'Fora do painel', contagem: todas.filter((p) => p.portal).length },
          ]}
        />
        <CampoBusca id="rel-pausas-busca" valor={busca} onChange={setBusca} onLimpar={() => setBusca('')} placeholder="Buscar item, código, quem pausou ou motivo" style={{ flex: '1 1 260px', maxWidth: 420 }} />
      </div>

      {erro && !carregando ? (
        <Secao>
          <EstadoVazio tipo="bad" icone={<AlertTriangle size={22} />} titulo="Não consegui montar o relatório" texto={erro} acao={<Botao variante="secundario" onClick={carregar}><RefreshCw size={16} /> Tentar de novo</Botao>} />
        </Secao>
      ) : (
        <>
          <div style={gradeKpi}>
            <Kpi carregando={carregando} rotulo="Pausas no período" valor={n0(iniciadas.length)} sub={`${n0(itensDistintos)} itens diferentes`} />
            <Kpi carregando={carregando} rotulo="Reativações" valor={n0(reativadas.length)} sub={`${n0(reativadas.filter((p) => p.encerrada_por === 'automático').length)} automáticas (fim do prazo)`} />
            <Kpi carregando={carregando} rotulo="Tempo com item fora do cardápio" valor={duracao(minutosFora)} sub={itensDistintos > 1 && somaItemAItem - minutosFora >= 1 ? `somando item a item: ${duracao(somaItemAItem)}` : 'dentro do período'} />
            <Kpi carregando={carregando} rotulo="Ainda pausados agora" valor={n0(ativas.length)} destaque={ativas.length ? 'var(--warn)' : undefined} sub={ativas.length ? 'veja em Rupturas' : 'nada fora do ar'} />
          </div>

          {!carregando && !filtradas.length ? (
            <Secao>
              {temFiltro && todas.length ? (
                <EstadoVazio compacto icone={<PauseCircle size={22} />} titulo="O filtro não achou nenhuma pausa" texto={`Há ${n0(todas.length)} pausas no período fora deste filtro.`} acao={<Botao variante="secundario" onClick={() => { setOrigem('todas'); setBusca('') }}>Limpar filtros</Botao>} />
              ) : (
                <EstadoVazio compacto icone={<PauseCircle size={22} />} titulo="Nenhuma pausa neste período" texto="Quando um item ou complemento for pausado (pelo painel ou no portal da plataforma), ele aparece aqui com quem pausou, o motivo e quando voltou." />
              )}
            </Secao>
          ) : (
            <>
              <div style={gradeDupla}>
                <Secao titulo="Pausas por dia" nota="Pausas iniciadas em cada dia">
                  {carregando ? <Esqueleto h={140} /> : <Colunas dados={dias} valor={(d) => d.pausas} rotuloX={(d) => diaCurto(d.dia)} formatar={(d) => `${d.pausas} pausas`} descricao="Pausas iniciadas por dia" />}
                </Secao>
                <Secao titulo="Reativações por dia" nota="Itens que voltaram ao cardápio em cada dia">
                  {carregando ? <Esqueleto h={140} /> : <Colunas dados={dias} valor={(d) => d.reativacoes} rotuloX={(d) => diaCurto(d.dia)} formatar={(d) => `${d.reativacoes} reativações`} descricao="Reativações por dia" />}
                </Secao>
              </div>

              <div style={gradeDupla}>
                <Secao titulo="Itens pausados mais vezes" nota="Quantidade de pausas · tempo fora do cardápio no período">
                  {carregando ? <Esqueleto h={160} /> : <Ranking linhas={rankItens} />}
                </Secao>
                <Secao titulo="Itens mais tempo fora do cardápio" nota="Soma do tempo pausado dentro do período">
                  {carregando ? <Esqueleto h={160} /> : <Ranking linhas={rankTempo} formatarValor={duracao} />}
                </Secao>
                <Secao titulo="Quem pausou" nota="“Portal do 99/iFood” = pausado fora do painel; a plataforma não informa a pessoa">
                  {carregando ? <Esqueleto h={120} /> : <Ranking linhas={rankQuem} />}
                </Secao>
                <Secao titulo="Motivos">
                  {carregando ? <Esqueleto h={120} /> : <Ranking linhas={rankMotivo} />}
                </Secao>
                <Secao titulo="Como os itens voltaram">
                  {carregando ? <Esqueleto h={100} /> : <Ranking linhas={rankVolta} />}
                </Secao>
              </div>

              <Secao
                titulo="Todas as pausas"
                nota={
                  filtradas.length > MAX_LINHAS_TELA
                    ? `Mostrando as ${MAX_LINHAS_TELA} mais recentes de ${n0(filtradas.length)} — o CSV traz todas.`
                    : `${n0(filtradas.length)} pausas, da mais recente para a mais antiga. Pausas fora do painel mostram a hora em que foram detectadas.`
                }
              >
                {carregando ? (
                  <div style={{ display: 'flex', flexDirection: 'column', gap: 10 }}>
                    {[0, 1, 2, 3].map((i) => <Esqueleto key={i} h={36} />)}
                  </div>
                ) : (
                  <Tabela colunas={colunas} linhas={filtradas.slice(0, MAX_LINHAS_TELA)} vazio="Nenhuma pausa." />
                )}
              </Secao>
            </>
          )}
        </>
      )}
    </div>
  )
}
