import { useMemo, useState } from 'react'
import { ChevronDown, ChevronRight, Play } from 'lucide-react'
import { Botao, BotaoIcone, Dialogo, Marcador, OpcaoMarcavel } from '../ds'

// "Reativar todas" nas lojas: depois de ler as rupturas de cada loja, deixa escolher o que volta.
// Cada loja tem uma caixa (marca/desmarca tudo dela) e abre pra desmarcar itens específicos —
// tem dia em que uma loja não pode ser reativada, ou um item precisa continuar pausado.
// `porLoja`: [{ loja, tarefas, semId, erro? }] (ver lerRupturasTodasLojas no App).

const chaveDe = (loja, t) => `${loja.merchant_id}|${t.tipo}|${t.id}`
const semFundo = { background: undefined, borderBottom: 0 }

export function ReativarTodasModal({ porLoja, avisoSemId, onConfirmar, onClose }) {
  const comItens = useMemo(() => porLoja.filter((r) => r.tarefas.length), [porLoja])
  const comFalha = useMemo(() => porLoja.filter((r) => r.erro), [porLoja])
  const [marcados, setMarcados] = useState(() => new Set(comItens.flatMap((r) => r.tarefas.map((t) => chaveDe(r.loja, t)))))
  const [abertas, setAbertas] = useState(() => new Set())

  const total = comItens.reduce((s, r) => s + r.tarefas.length, 0)
  const n = marcados.size

  function alternar(chaves, ligar) {
    setMarcados((prev) => {
      const novo = new Set(prev)
      chaves.forEach((k) => (ligar ? novo.add(k) : novo.delete(k)))
      return novo
    })
  }

  function alternarAberta(id) {
    setAbertas((prev) => {
      const novo = new Set(prev)
      if (novo.has(id)) novo.delete(id)
      else novo.add(id)
      return novo
    })
  }

  function confirmar() {
    const tarefas = comItens.flatMap((r) => r.tarefas.filter((t) => marcados.has(chaveDe(r.loja, t))))
    onConfirmar(tarefas)
  }

  const todasChaves = comItens.flatMap((r) => r.tarefas.map((t) => chaveDe(r.loja, t)))

  return (
    <Dialogo
      largura={600}
      eyebrow="Reativar em todas as lojas"
      titulo={`${total} ${total === 1 ? 'item pausado' : 'itens pausados'} em ${comItens.length} ${comItens.length === 1 ? 'loja' : 'lojas'}`}
      descricao="Desmarque a loja que não pode ser reativada hoje, ou abra a loja e desmarque os itens que devem continuar pausados."
      onClose={onClose}
      rodape={
        <>
          <Botao variante="link" tamanho="sm" onClick={() => alternar(todasChaves, n < total)}>
            {n < total ? 'Marcar tudo' : 'Desmarcar tudo'}
          </Botao>
          <span style={{ flex: 1 }} />
          <Botao variante="secundario" tamanho="lg" onClick={onClose}>
            Cancelar
          </Botao>
          <Botao variante="reativar" tamanho="lg" disabled={!n} onClick={confirmar}>
            <Play size={16} /> {n ? `Reativar ${n}` : 'Nada marcado'}
          </Botao>
        </>
      }
    >
      <div style={{ border: '1px solid var(--borda)', borderRadius: 12, overflow: 'hidden' }}>
        {comItens.map((r, k) => {
          const id = r.loja.merchant_id
          const chaves = r.tarefas.map((t) => chaveDe(r.loja, t))
          const qtd = chaves.filter((c) => marcados.has(c)).length
          const estado = qtd === 0 ? false : qtd === chaves.length ? true : 'parcial'
          const aberta = abertas.has(id)
          return (
            <div key={id} style={{ borderTop: k ? '1px solid var(--linha)' : 0 }}>
              <div style={{ display: 'flex', alignItems: 'center', paddingRight: 8 }}>
                <OpcaoMarcavel
                  marcado={estado}
                  onClick={() => alternar(chaves, qtd < chaves.length)}
                  style={{ ...semFundo, flex: 1, minHeight: 50 }}
                  extra={
                    <span className="fonte-mono" style={{ fontSize: 13, color: qtd ? 'var(--t2)' : 'var(--t3)', flexShrink: 0 }}>
                      {qtd === chaves.length ? chaves.length : `${qtd}/${chaves.length}`}
                    </span>
                  }
                >
                  <span style={{ display: 'block', fontWeight: 600, color: qtd ? 'var(--t1)' : 'var(--t3)', whiteSpace: 'nowrap', overflow: 'hidden', textOverflow: 'ellipsis' }}>{r.loja.nome}</span>
                  {!qtd && <span style={{ display: 'block', fontSize: 12, color: 'var(--t3)' }}>fica pausada hoje</span>}
                </OpcaoMarcavel>
                <BotaoIcone rotulo={aberta ? `Esconder itens de ${r.loja.nome}` : `Ver itens de ${r.loja.nome}`} aria-expanded={aberta} onClick={() => alternarAberta(id)}>
                  {aberta ? <ChevronDown size={16} /> : <ChevronRight size={16} />}
                </BotaoIcone>
              </div>
              {aberta && (
                <div style={{ borderTop: '1px solid var(--linha)', paddingLeft: 30 }}>
                  {r.tarefas.map((t, n) => {
                    const c = chaveDe(r.loja, t)
                    const on = marcados.has(c)
                    return (
                      <OpcaoMarcavel
                        key={`${c}-${n}`}
                        marcado={on}
                        onClick={() => alternar([c], !on)}
                        style={{ ...semFundo, minHeight: 44 }}
                        extra={t.codigo_pdv ? <span className="fonte-mono" style={{ fontSize: 12, color: 'var(--t3)', flexShrink: 0 }}>{t.codigo_pdv}</span> : null}
                      >
                        <span style={{ display: 'block', color: on ? 'var(--t1)' : 'var(--t3)', whiteSpace: 'nowrap', overflow: 'hidden', textOverflow: 'ellipsis' }}>
                          {t.nome}
                          {t.tipo === 'opcao' && <span style={{ color: 'var(--t3)', fontSize: 12 }}> · complemento</span>}
                        </span>
                      </OpcaoMarcavel>
                    )
                  })}
                </div>
              )}
            </div>
          )
        })}
      </div>

      {(comFalha.length > 0 || avisoSemId) && (
        <div style={{ display: 'flex', flexDirection: 'column', gap: 6, fontSize: 13, color: 'var(--t2)' }}>
          {comFalha.map((r) => (
            <span key={r.loja.merchant_id} style={{ display: 'flex', alignItems: 'center', gap: 8 }}>
              <span style={{ opacity: 0.5, display: 'flex' }}>
                <Marcador estado={false} tamanho={16} />
              </span>
              <span style={{ flex: 1, minWidth: 0 }}>
                {r.loja.nome}: <span style={{ color: 'var(--bad)' }}>não li · {r.erro}</span>
              </span>
            </span>
          ))}
          {avisoSemId && <span>{avisoSemId}</span>}
        </div>
      )}
    </Dialogo>
  )
}
