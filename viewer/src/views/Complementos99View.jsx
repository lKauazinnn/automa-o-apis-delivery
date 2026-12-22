import { useState } from 'react'
import { Layers, Pause, Pencil, Play, RefreshCw, Search } from 'lucide-react'
import { Botao, BotaoIcone, CampoBusca, EstadoVazio, Esqueleto, Etiqueta, MONO } from '../ds'
import { bateNoNome, termosBusca } from '../pausas'

const brl = (v) => (v || 0).toLocaleString('pt-BR', { style: 'currency', currency: 'BRL' })

function FormNome({ opcao, onSalvar, onFechar }) {
  const [nome, setNome] = useState(opcao.origemNome ? opcao.name : '')
  const [salvando, setSalvando] = useState(false)
  async function salvar(e) {
    e.preventDefault()
    if (!nome.trim()) return
    setSalvando(true)
    const ok = await onSalvar(opcao, nome.trim())
    setSalvando(false)
    if (ok) onFechar()
  }
  return (
    <form onSubmit={salvar} style={{ display: 'flex', flexWrap: 'wrap', gap: 8, marginTop: 6 }}>
      <input autoFocus className="ds-input" maxLength={80} value={nome} onChange={(e) => setNome(e.target.value)} placeholder="Nome que aparece no painel" aria-label={`Nome da opção ${opcao.id}`} style={{ flex: '1 1 180px', minWidth: 0 }} />
      <Botao type="submit" variante="primario" tamanho="sm" disabled={salvando || !nome.trim()}>
        Salvar
      </Botao>
      <Botao type="button" variante="secundario" tamanho="sm" onClick={onFechar}>
        Cancelar
      </Botao>
    </form>
  )
}

function LinhaOpcao({ opcao, executando, podeNomear, onNomear, onPausar, onReativar }) {
  const [editando, setEditando] = useState(false)
  const pausada = opcao.status === 'UNAVAILABLE'
  const alvo = { chave: `opcao:${opcao.id}`, tipo: 'opcao', id: opcao.id, grupoId: '99food', nome: opcao.name, codigo_pdv: opcao.externalCode || '', status: opcao.status }
  const obs = opcao.semIdIntegracao
    ? 'Sem ID no 99: só dá pra pausar pelo portal'
    : opcao.tambemItem
      ? 'Também vendido sozinho: pause pela aba Itens'
      : !opcao.statusConhecido && !pausada
        ? 'O 99 não informa se está pausado no portal'
        : ''
  return (
    <div style={{ display: 'flex', alignItems: 'center', gap: 12, minHeight: 60, padding: '10px 16px', borderTop: '1px solid var(--linha)' }}>
      <div style={{ flex: 1, minWidth: 0 }}>
        <div style={{ display: 'flex', flexWrap: 'wrap', alignItems: 'center', gap: 8 }}>
          <span style={{ fontSize: 14, fontWeight: 600, color: 'var(--t1)' }}>{opcao.name}</span>
          {!opcao.origemNome && <Etiqueta>Sem nome no 99</Etiqueta>}
          {pausada && <Etiqueta tipo="warn">Pausado</Etiqueta>}
        </div>
        <div style={{ fontSize: 12.5, color: 'var(--t3)', marginTop: 2 }}>
          <span style={{ fontFamily: MONO }}>
            {opcao.externalCode ? `ID ${opcao.externalCode} · ` : ''}
            {brl(opcao.price?.value)}
          </span>
          {obs && ` · ${obs}`}
        </div>
        {editando && <FormNome opcao={opcao} onSalvar={onNomear} onFechar={() => setEditando(false)} />}
      </div>
      {podeNomear && !opcao.semIdIntegracao && opcao.origemNome !== '99' && !editando && (
        <BotaoIcone rotulo={`Dar nome a ${opcao.name} (só no painel)`} tamanho={44} onClick={() => setEditando(true)}>
          <Pencil size={16} />
        </BotaoIcone>
      )}
      {!opcao.semIdIntegracao && !opcao.tambemItem && (
        <Botao variante={pausada ? 'reativar' : 'secundario'} tamanho="sm" disabled={executando} onClick={() => (pausada ? onReativar(alvo) : onPausar(alvo))} aria-label={`${pausada ? 'Reativar' : 'Pausar'} ${opcao.name}`}>
          {pausada ? <Play size={16} /> : <Pause size={16} />}
          {pausada ? 'Reativar' : 'Pausar'}
        </Botao>
      )}
    </div>
  )
}

// Complementos que batem na busca/filtro, dentro da própria lista de Itens: quem procura "galeto"
// quer o galeto, não importa se no 99 ele é item ou opção de um grupo.
const LIMITE_NA_LISTA = 8
export function ComplementosNaLista({ opcoes, onVerTodos, ...acoes }) {
  return (
    <div style={{ borderBottom: '1px solid var(--linha)' }}>
      <div style={{ padding: '12px 16px 8px', fontSize: 13, fontWeight: 600, color: 'var(--t2)' }}>
        Complementos <span style={{ fontFamily: MONO, fontSize: 12, fontWeight: 500, color: 'var(--t3)' }}>{opcoes.length}</span>
      </div>
      {opcoes.slice(0, LIMITE_NA_LISTA).map((o) => (
        <LinhaOpcao key={o.id} opcao={o} {...acoes} />
      ))}
      {opcoes.length > LIMITE_NA_LISTA && (
        <div style={{ padding: '10px 16px', borderTop: '1px solid var(--linha)' }}>
          <Botao variante="secundario" tamanho="sm" onClick={onVerTodos}>
            Ver os {opcoes.length} complementos
          </Botao>
        </div>
      )}
    </div>
  )
}

// Opções dentro dos grupos do 99 (bebida, acompanhamento, proteína...). Elas não vêm na lista de
// itens do 99, então sem esta tela ficavam invisíveis no painel.
export function Complementos99View({ grupos, carregando, erro, busca, onBusca, onRecarregar, executando, podeNomear, onNomear, onPausar, onReativar }) {
  const termos = termosBusca(busca)
  const visiveis = (grupos || [])
    .map((g) => ({ ...g, options: termos.length ? g.options.filter((o) => bateNoNome({ nome: o.name, codigo_pdv: o.externalCode }, termos)) : g.options }))
    .filter((g) => g.options.length || !termos.length)
  const total = new Set((grupos || []).flatMap((g) => g.options.map((o) => o.id))).size

  return (
    <div style={{ display: 'flex', flexDirection: 'column', gap: 16, maxWidth: 960, width: '100%' }}>
      <div style={{ display: 'flex', alignItems: 'center', gap: 10 }}>
        <CampoBusca valor={busca} onChange={onBusca} onLimpar={() => onBusca('')} placeholder="Buscar complemento ou ID" aria-label="Buscar complemento" icone={<Search size={16} />} style={{ flex: 1, minWidth: 0 }} />
        <BotaoIcone rotulo="Recarregar complementos" tamanho={44} onClick={onRecarregar} disabled={carregando}>
          <RefreshCw size={16} className={carregando ? 'animate-spin' : ''} />
        </BotaoIcone>
      </div>
      {grupos && (
        <p style={{ margin: 0, fontSize: 13, color: 'var(--t2)', lineHeight: 1.5 }}>
          {total} opções em {grupos.length} grupos. A mesma opção pode estar em vários grupos; pausar uma vez vale para todos.
        </p>
      )}
      {erro && (
        <div role="alert" style={{ display: 'flex', alignItems: 'center', gap: 10, padding: '10px 12px', borderRadius: 9, background: 'var(--bad-bg)', border: '1px solid var(--bad-bd)', fontSize: 13, color: 'var(--t1)' }}>
          <span style={{ flex: 1 }}>{erro}</span>
          <Botao variante="secundario" tamanho="sm" onClick={onRecarregar}>
            Tentar de novo
          </Botao>
        </div>
      )}
      {!grupos && carregando && [0, 1, 2, 3].map((k) => <Esqueleto key={k} h={64} r={12} />)}
      {grupos && visiveis.length === 0 && (
        <EstadoVazio
          icone={<Layers size={22} />}
          titulo={termos.length ? 'Nenhum complemento bate com a busca' : 'Esta loja não tem complementos no 99'}
          texto={termos.length ? `Existem ${total} opções fora desta busca.` : ''}
          acao={
            termos.length ? (
              <Botao variante="secundario" tamanho="sm" onClick={() => onBusca('')}>
                Limpar busca
              </Botao>
            ) : null
          }
        />
      )}
      {visiveis.map((g) => (
        <section key={g.id} style={{ background: 'var(--card)', border: '1px solid var(--borda)', borderRadius: 12, overflow: 'hidden' }}>
          <div style={{ padding: '12px 16px' }}>
            <h3 style={{ margin: 0, fontSize: 15, fontWeight: 600, color: 'var(--t1)' }}>
              {g.name} <span style={{ fontFamily: MONO, fontSize: 12, fontWeight: 500, color: 'var(--t3)' }}>{g.options.length}</span>
            </h3>
            {g.usadoEm?.length > 0 && (
              <div style={{ fontSize: 12.5, color: 'var(--t3)', marginTop: 2 }}>
                Em: {g.usadoEm.slice(0, 4).join(', ')}
                {g.usadoEm.length > 4 ? ` e mais ${g.usadoEm.length - 4}` : ''}
              </div>
            )}
          </div>
          {g.options.map((o, n) => (
            <LinhaOpcao key={`${o.id}-${n}`} opcao={o} executando={executando} podeNomear={podeNomear} onNomear={onNomear} onPausar={onPausar} onReativar={onReativar} />
          ))}
        </section>
      ))}
    </div>
  )
}
