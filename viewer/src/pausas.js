// Motivos e prazos da pausa de item/complemento — o mesmo menu nas três portas de entrada
// (toggle da linha, seleção em massa e pausa por insumo).

export const MOTIVOS_PAUSA = ['Acabou o estoque', 'Insumo em falta', 'Cozinha sobrecarregada', 'Problema no preparo']

function minutosAteFimDoDia() {
  const agora = new Date()
  const fim = new Date(agora)
  fim.setHours(23, 59, 0, 0)
  return Math.max(1, Math.round((fim - agora) / 60000))
}

// `minutos: null` = pausa manual (só volta quando alguém reativar) — é o padrão, igual ao
// comportamento de antes desta tela existir.
export const PRAZOS_PAUSA = [
  { chave: 'manual', label: 'Até eu reativar', minutos: () => null },
  { chave: '30', label: '30 min', minutos: () => 30 },
  { chave: '60', label: '1 hora', minutos: () => 60 },
  { chave: '120', label: '2 horas', minutos: () => 120 },
  { chave: '240', label: '4 horas', minutos: () => 240 },
  { chave: '720', label: '12 horas', minutos: () => 720 },
  { chave: 'fim_dia', label: 'Até o fim do dia', minutos: minutosAteFimDoDia },
]

export function normalizar(texto) {
  // Mesmo critério da busca de itens parecidos em App.jsx: NFD separa a letra do acento e
  // descartamos os code points de marca combinante (0x0300–0x036F).
  return Array.from(String(texto || '').toLowerCase().normalize('NFD'))
    .filter((ch) => {
      const codigo = ch.codePointAt(0)
      return codigo < 0x0300 || codigo > 0x036f
    })
    .join('')
    .trim()
}

// Busca do cardápio. Um critério só pra lista, contadores e celular (antes a lista comparava
// com acento e os contadores sem, e os números não batiam com o que aparecia).
// - ignora acento e maiúscula ("classico" acha "Clássico");
// - cada palavra digitada precisa ser o COMEÇO de alguma palavra do item, em qualquer ordem
//   ("bacon burg" acha "Burger Bacon"; "fritas g" acha "Fritas G" e não tudo que tem um "g");
// - procura em nome, código PDV, categoria e descrição — `bateNoNome` serve pra ordenar,
//   pondo primeiro quem bate pelo nome;
// - "gue/gui" = "ge/gi", porque o mesmo cardápio escreve "Burguer" e "Burger".
function palavrasBusca(texto) {
  return normalizar(texto).replace(/gu(?=[ei])/g, 'g').split(/[^a-z0-9]+/).filter(Boolean)
}

export function termosBusca(busca) {
  return palavrasBusca(busca)
}

function bate(palavras, termos) {
  return termos.every((t) => palavras.some((p) => p.startsWith(t)))
}

export function bateBusca(item, termos) {
  if (!termos.length) return true
  return bate(palavrasBusca(`${item.nome || ''} ${item.codigo_pdv || ''} ${item.categoria || ''} ${item.descricao || ''}`), termos)
}

// Chave de React pra cada item da lista. O itemId sozinho NÃO serve: o cardápio do 99 repete ID
// (3 "Cheese Burger" com o ID 18) e o React, com chave repetida, deixa cartões velhos presos na
// tela — a busca por "galeto" mostrava hambúrguer.
export function chavesUnicas(itens) {
  const vistas = {}
  return itens.map((i) => {
    const base = `${i.itemId}|${i.nome}|${i.categoria}`
    vistas[base] = (vistas[base] || 0) + 1
    return `${base}|${vistas[base]}`
  })
}

export function bateNoNome(item, termos) {
  return bate(palavrasBusca(`${item.nome || ''} ${item.codigo_pdv || ''}`), termos)
}

// Prefixos de porção/linha que não ajudam a identificar o "prato" em si
// (ex: "Com Ancho Black" / "Fam Ancho Black" / "Exec Ancho Black" são o mesmo corte, tamanhos diferentes).
const PALAVRAS_IGNORADAS = new Set([
  'com', 'de', 'da', 'do', 'das', 'dos', 'e', 'a', 'o', 'as', 'os', 'na', 'no', 'em', 'pra', 'ao', 'aos',
  'add', 'fam', 'exec', 'kids', 'promo', 'pro', 'week', 'def', 'fest', 'vt', 'esp', 'dose', 't',
])

export function palavrasChave(nome) {
  return normalizar(nome)
    .split(/[^a-z0-9]+/)
    .filter(Boolean)
    .filter((p) => p.length >= 4)
    .filter((p) => !/\d/.test(p))
    .filter((p) => !PALAVRAS_IGNORADAS.has(p))
}

// Sugestões de "parecidos" pra pausar/reativar junto: no máximo `limite`, as mais próximas primeiro.
// `forte` = tem TODAS as palavras-chave do item (ex.: "Fam Ancho Black" pra "Com Ancho Black") —
// só essas vêm marcadas. Compartilhar uma palavra só ("carne") não basta: antes vinham 20 itens
// marcados e um toque distraído tirava meio cardápio do ar.
export function sugestoesParecidas(item, todosItens, limite = 8) {
  const chave = palavrasChave(item.nome)
  if (!chave.length) return []
  return todosItens
    .filter((i) => i.itemId !== item.itemId)
    .map((i) => {
      const palavras = palavrasChave(i.nome)
      const comuns = chave.filter((p) => palavras.includes(p)).length
      return { item: i, comuns, forte: comuns === chave.length }
    })
    .filter((r) => r.comuns > 0)
    .sort((a, b) => b.comuns - a.comuns)
    .slice(0, limite)
}

export function horaCurta(iso) {
  return new Date(iso).toLocaleTimeString('pt-BR', { hour: '2-digit', minute: '2-digit' })
}

// "volta 14:30" quando é hoje, "volta 14/10 08:00" quando passa da meia-noite.
export function rotuloVolta(iso) {
  const data = new Date(iso)
  const hoje = new Date()
  if (data.toDateString() === hoje.toDateString()) return `volta ${horaCurta(iso)}`
  return `volta ${data.toLocaleDateString('pt-BR', { day: '2-digit', month: '2-digit' })} ${horaCurta(iso)}`
}

export function tempoRestante(iso) {
  const min = Math.ceil((new Date(iso).getTime() - Date.now()) / 60000)
  if (min <= 0) return 'reativando...'
  if (min < 60) return `em ${min} min`
  const h = Math.floor(min / 60)
  return `em ${h}h${String(min % 60).padStart(2, '0')}`
}

export function tempoDesde(iso) {
  const min = Math.max(0, Math.floor((Date.now() - new Date(iso).getTime()) / 60000))
  if (min < 1) return 'agora há pouco'
  if (min < 60) return `há ${min} min`
  if (min < 1440) return `há ${Math.floor(min / 60)}h${String(min % 60).padStart(2, '0')}`
  return `há ${Math.floor(min / 1440)} dia(s)`
}

// Categorias que a loja usa pra guardar item desligado de propósito (ex: "Agrupados e desativados"
// no 99). O que está nelas não é ruptura: fica fora da lista de Rupturas e nunca é reativado em massa.
const CATEGORIAS_IGNORADAS = ['agrupados e desativados']
export function emCategoriaIgnorada(item) {
  const cat = normalizar(item?.categoria).replace(/\s+/g, ' ').trim()
  return CATEGORIAS_IGNORADAS.includes(cat)
}

// Corpo do POST /pausas/sincronizar: o status de cada item do cardápio recém-lido. Fica de fora o
// que não é ruptura (categoria ignorada) e item do 99 sem ID (não dá pra casar com nada).
export function corpoSincronizarPausas(itens, plataforma) {
  const validos = (itens || []).filter((i) => i.itemId && !i.semIdIntegracao)
  return {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({
      plataforma: plataforma === '99food' ? '99food' : 'ifood',
      pausados: validos
        .filter((i) => i.status === 'UNAVAILABLE' && !emCategoriaIgnorada(i))
        .map((i) => ({ id: i.itemId, nome: i.nome, codigo_pdv: i.codigo_pdv || '' })),
      disponiveis: validos.filter((i) => i.status === 'AVAILABLE').map((i) => i.itemId),
    }),
  }
}

// Pausa aberta automaticamente porque o item apareceu pausado no portal (ver backend
// /api/pausas/sincronizar): o "pausado_em" é a hora em que o painel VIU, não a hora da pausa.
export function pausaDoPortal(pausa) {
  return /^portal do /i.test(pausa?.pausado_por || '')
}

// "14:02" se for hoje, "12/11 14:02" se não.
export function dataHoraCurta(iso) {
  const d = new Date(iso)
  if (d.toDateString() === new Date().toDateString()) return horaCurta(iso)
  return `${d.toLocaleDateString('pt-BR', { day: '2-digit', month: '2-digit' })} ${horaCurta(iso)}`
}

// Minutos em que PELO MENOS UMA das pausas estava ativa (junta os intervalos que se sobrepõem).
// 7 itens pausados juntos das 10h às 20h30 = 10h30, não 7 × 10h30. Cada pausa traz
// iniP/fimP já recortados ao período.
export function uniaoMinutos(lista) {
  const iv = lista.filter((p) => p.fimP > p.iniP).map((p) => [p.iniP, p.fimP]).sort((a, b) => a[0] - b[0])
  let total = 0
  let ini = null
  let fim = null
  for (const [a, b] of iv) {
    if (fim == null || a > fim) {
      if (fim != null) total += fim - ini
      ini = a
      fim = b
    } else if (b > fim) fim = b
  }
  if (fim != null) total += fim - ini
  return total / 60000
}
