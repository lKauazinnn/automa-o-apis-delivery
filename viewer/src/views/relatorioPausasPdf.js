// PDF do Relatório de pausas (aba do Histórico). Carregado sob demanda (import dinâmico) pra
// jsPDF não pesar o painel. Recebe os dados JÁ agregados pela tela, então o PDF mostra
// exatamente o que está filtrado lá. A4 retrato, com a marca do cliente (white-label).
import { jsPDF } from 'jspdf'
import autoTable from 'jspdf-autotable'
import { tokensDaMarca } from '../marca'

// Cores de status do design system (tema claro) — nunca a cor da marca pra status.
const COR = {
  ink: '#12151B',
  ink2: '#4B5361',
  ink3: '#626A79',
  borda: '#DFE2E7',
  linha: '#ECEEF1',
  fundo: '#F4F5F7',
  pausado: '#A35406',
  pausadoBg: '#FBF1E6',
  ok: '#1A7F4B',
  okBg: '#E8F4EE',
}
const A4 = { w: 210, h: 297 }
const M = 14 // margem lateral (mm)

const rgb = (hex) => {
  const h = hex.replace('#', '')
  return [0, 2, 4].map((i) => parseInt(h.slice(i, i + 2), 16))
}

// As fontes padrão do PDF só têm Latin-1: troca a tipografia comum e descarta o resto (emoji etc.).
function t(texto) {
  return String(texto ?? '')
    .replace(/[“”„]/g, '"')
    .replace(/[‘’]/g, "'")
    .replace(/[–—]/g, '-')
    .replace(/…/g, '...')
    .replace(/→/g, '->')
    .replace(/[^\n\x20-\xFF]/g, '')
}

// Logo do cliente (png/jpeg/svg/webp em data URL) → PNG via canvas, com proporção.
function logoComoPng(dataUrl) {
  return new Promise((resolve) => {
    if (!dataUrl || !/^data:image\//.test(dataUrl)) return resolve(null)
    const img = new Image()
    img.onload = () => {
      try {
        const escala = Math.min(1, 600 / Math.max(img.naturalWidth || 1, img.naturalHeight || 1))
        const w = Math.max(1, Math.round((img.naturalWidth || 300) * escala))
        const h = Math.max(1, Math.round((img.naturalHeight || 300) * escala))
        const c = document.createElement('canvas')
        c.width = w
        c.height = h
        c.getContext('2d').drawImage(img, 0, 0, w, h)
        resolve({ url: c.toDataURL('image/png'), w, h })
      } catch {
        resolve(null)
      }
    }
    img.onerror = () => resolve(null)
    img.src = dataUrl
  })
}

const dataHora = (iso) =>
  iso ? new Date(iso).toLocaleString('pt-BR', { day: '2-digit', month: '2-digit', year: '2-digit', hour: '2-digit', minute: '2-digit' }).replace(',', '') : '-'
// Versão curta pra tabela longa (o ano já está no cabeçalho): "16/12 10:05".
const dataHoraCurta = (iso) =>
  iso ? new Date(iso).toLocaleString('pt-BR', { day: '2-digit', month: '2-digit', hour: '2-digit', minute: '2-digit' }).replace(',', '') : '-'

/**
 * dados: {
 *   loja, marca: {nome, cor, logo}, rotuloPeriodo, inicio, fim, filtros: string[],
 *   kpis: {pausas, itens, reativacoes, automaticas, tempoFora (sem dupla contagem), somaItemAItem, ativas},
 *   dias: [{dia:'AAAA-MM-DD', pausas, reativacoes}],
 *   rankings: {itens, tempo, quem, motivos, volta}: [{rotulo, valor, minutos}],
 *   pausas: [...linhas enriquecidas, com minTotal, minNoPeriodo, portal],
 *   duracao: fn(min) -> texto, comoVoltou: fn(p) -> texto
 * }
 */
export async function gerarPdfPausas(dados) {
  const { duracao, comoVoltou } = dados
  const doc = new jsPDF({ unit: 'mm', format: 'a4', orientation: 'portrait' })
  const tk = tokensDaMarca(dados.marca?.cor, 'claro')
  const corMarca = tk.marca
  const corSobreMarca = tk.marcaTexto
  const nomeMarca = t(dados.marca?.nome || 'PausaFast')
  const largura = A4.w - 2 * M
  const fill = (hex) => doc.setFillColor(...rgb(hex))
  const ink = (hex) => doc.setTextColor(...rgb(hex))
  const draw = (hex) => doc.setDrawColor(...rgb(hex))
  const fonte = (tamanho, peso = 'normal') => {
    doc.setFont('helvetica', peso)
    doc.setFontSize(tamanho)
  }

  // ───────────── cabeçalho (só na 1ª página; as demais ganham uma faixa fina no fim)
  const altCab = 44
  fill(corMarca)
  doc.rect(0, 0, A4.w, altCab, 'F')
  let xTitulo = M
  const logo = await logoComoPng(dados.marca?.logo)
  if (logo) {
    const h = 16
    const w = Math.min(40, (logo.w / logo.h) * h)
    // fundo branco arredondado atrás da logo, pra qualquer logo ficar legível sobre a cor da marca
    fill('#FFFFFF')
    doc.roundedRect(M, 9, w + 6, h + 6, 2.5, 2.5, 'F')
    doc.addImage(logo.url, 'PNG', M + 3, 12, w, h)
    xTitulo = M + w + 12
  }
  ink(corSobreMarca)
  fonte(9.5, 'bold')
  doc.text(nomeMarca, xTitulo, 14)
  fonte(21, 'bold')
  doc.text('Relatório de pausas', xTitulo, 24)
  fonte(10.5)
  doc.text(doc.splitTextToSize(t(`${dados.loja} · ${dados.rotuloPeriodo}`), A4.w - xTitulo - 60), xTitulo, 31)
  fonte(8.5)
  const agora = new Date()
  doc.text(`Gerado em ${agora.toLocaleDateString('pt-BR')} às ${agora.toLocaleTimeString('pt-BR', { hour: '2-digit', minute: '2-digit' })}`, A4.w - M, 14, { align: 'right' })
  if (dados.filtros.length) doc.text(doc.splitTextToSize(t(`Filtros: ${dados.filtros.join(' · ')}`), 58), A4.w - M, 19, { align: 'right' })

  let y = altCab + 10

  // ───────────── frase de resumo
  const k = dados.kpis
  const frase = k.pausas
    ? `No período, ${k.itens} ${k.itens === 1 ? 'item foi pausado' : 'itens diferentes foram pausados'} ${k.pausas} ${k.pausas === 1 ? 'vez' : 'vezes'} e a loja teve item fora do cardápio por ${duracao(k.tempoFora)}${k.itens > 1 && k.somaItemAItem - k.tempoFora >= 1 ? ` (somando item a item, ${duracao(k.somaItemAItem)}, porque havia itens pausados ao mesmo tempo)` : ''}. ${k.reativacoes} ${k.reativacoes === 1 ? 'voltou' : 'voltaram'} ao cardápio${k.automaticas ? ` (${k.automaticas} automaticamente, no fim do prazo)` : ''}${k.ativas ? ` e ${k.ativas} ${k.ativas === 1 ? 'continua pausado' : 'continuam pausados'} agora.` : ', e nada está pausado agora.'}`
    : 'Nenhuma pausa no período com os filtros escolhidos.'
  ink(COR.ink)
  fonte(11)
  const linhasFrase = doc.splitTextToSize(t(frase), largura)
  doc.text(linhasFrase, M, y)
  y += linhasFrase.length * 5 + 4

  // ───────────── KPIs
  const kpis = [
    { r: 'Pausas no período', v: String(k.pausas), s: `${k.itens} itens diferentes` },
    { r: 'Reativações', v: String(k.reativacoes), s: `${k.automaticas} automáticas` },
    { r: 'Com item fora do cardápio', v: duracao(k.tempoFora), s: k.itens > 1 && k.somaItemAItem - k.tempoFora >= 1 ? `item a item: ${duracao(k.somaItemAItem)}` : 'dentro do período' },
    { r: 'Ainda pausados', v: String(k.ativas), s: k.ativas ? 'fora do ar agora' : 'nada fora do ar', alerta: k.ativas > 0 },
  ]
  const gap = 4
  const wK = (largura - gap * 3) / 4
  kpis.forEach((c, i) => {
    const x = M + i * (wK + gap)
    fill(c.alerta ? COR.pausadoBg : COR.fundo)
    doc.roundedRect(x, y, wK, 25, 2, 2, 'F')
    fill(c.alerta ? COR.pausado : corMarca)
    doc.rect(x, y + 3, 1.2, 19, 'F')
    ink(COR.ink2)
    fonte(8.5)
    doc.text(t(c.r), x + 5, y + 7)
    ink(c.alerta ? COR.pausado : COR.ink)
    fonte(17, 'bold')
    doc.text(t(c.v), x + 5, y + 16)
    ink(COR.ink3)
    fonte(7.5)
    doc.text(t(c.s), x + 5, y + 21.5)
  })
  y += 25 + 10

  // ───────────── barras por dia (duas séries, cada uma no seu gráfico: um eixo por gráfico)
  const titulo = (txt, yy, x = M) => {
    ink(COR.ink)
    fonte(12, 'bold')
    doc.text(t(txt), x, yy)
  }
  const grafico = (x, yy, w, h, serie, cor, rotulo) => {
    ink(COR.ink2)
    fonte(9, 'bold')
    doc.text(t(rotulo), x, yy)
    const topo = yy + 4
    const base = topo + h
    const mx = Math.max(1, ...dados.dias.map((d) => d[serie]))
    const n = dados.dias.length
    const passo = w / n
    const larg = Math.max(0.8, Math.min(8, passo * 0.68))
    draw(COR.linha)
    doc.setLineWidth(0.2)
    ;[0.5, 1].forEach((f) => doc.line(x, base - h * f, x + w, base - h * f))
    draw(COR.borda)
    doc.setLineWidth(0.3)
    doc.line(x, base, x + w, base)
    const cada = Math.ceil(n / 8) // no máximo ~8 rótulos de data
    dados.dias.forEach((d, i) => {
      const v = d[serie]
      const cx = x + passo * i + passo / 2
      if (v) {
        const hb = (v / mx) * h
        fill(cor)
        doc.roundedRect(cx - larg / 2, base - hb, larg, hb, Math.min(1, larg / 3), Math.min(1, larg / 3), 'F')
        if (n <= 16 || v === mx) {
          ink(COR.ink)
          fonte(6.5, 'bold')
          doc.text(String(v), cx, base - hb - 1.2, { align: 'center' })
        }
      }
      if (i % cada === 0 || i === n - 1) {
        ink(COR.ink3)
        fonte(6.5)
        doc.text(d.dia.slice(8, 10) + '/' + d.dia.slice(5, 7), cx, base + 4, { align: 'center' })
      }
    })
    return base + 6
  }
  titulo('Pausas e reativações por dia', y)
  y += 7
  const wG = (largura - 10) / 2
  const fimG = Math.max(
    grafico(M, y, wG, 30, 'pausas', COR.pausado, 'Pausas iniciadas'),
    grafico(M + wG + 10, y, wG, 30, 'reativacoes', COR.ok, 'Itens que voltaram ao cardápio'),
  )
  y = fimG + 8

  // ───────────── rankings (tabelas lado a lado)
  const estiloTabela = {
    theme: 'plain',
    styles: { font: 'helvetica', fontSize: 8.5, textColor: rgb(COR.ink), cellPadding: { top: 1.8, bottom: 1.8, left: 2, right: 2 }, lineColor: rgb(COR.linha), lineWidth: { bottom: 0.2 } },
    headStyles: { fontStyle: 'bold', fontSize: 7.5, textColor: rgb(COR.ink3), fillColor: rgb(COR.fundo), lineWidth: { bottom: 0.3 }, lineColor: rgb(COR.borda) },
    margin: { left: M, right: M, top: 20, bottom: 18 },
  }
  // r: { titulo, linhas, cols: [rótulo, valor], fmt, tempo (mostra coluna "Tempo fora") }
  const ranking = (r, x, w, yy) => {
    ink(COR.ink)
    fonte(10.5, 'bold')
    doc.text(t(r.titulo), x, yy)
    autoTable(doc, {
      ...estiloTabela,
      startY: yy + 2.5,
      margin: { ...estiloTabela.margin, left: x, right: A4.w - x - w },
      tableWidth: w,
      head: [[t(r.cols[0]), t(r.cols[1]), ...(r.tempo ? ['Tempo fora'] : [])]],
      body: r.linhas.length
        ? r.linhas.map((l) => [t(l.rotulo), r.fmt(l.valor), ...(r.tempo ? [duracao(l.minutos)] : [])])
        : [['Nada no período', '', ...(r.tempo ? [''] : [])]],
      columnStyles: { 1: { halign: 'right', cellWidth: r.tempo ? 15 : 22 }, 2: { halign: 'right', cellWidth: 19 } },
    })
    return doc.lastAutoTable.finalY
  }
  const lado = (largura - 8) / 2
  const linhaRanking = (esq, dir) => {
    if (y > A4.h - 60) {
      doc.addPage()
      y = 24
    }
    const yE = ranking(esq, M, lado, y)
    const yD = dir ? ranking(dir, M + lado + 8, lado, y) : yE
    y = Math.max(yE, yD) + 9
  }
  const n = (v) => String(Math.round(v))
  const R = dados.rankings
  linhaRanking(
    { titulo: 'Itens pausados mais vezes', linhas: R.itens, cols: ['Item', 'Pausas'], fmt: n, tempo: true },
    { titulo: 'Itens mais tempo fora do cardápio', linhas: R.tempo, cols: ['Item', 'Tempo fora'], fmt: duracao },
  )
  linhaRanking(
    { titulo: 'Quem pausou', linhas: R.quem, cols: ['Quem', 'Pausas'], fmt: n, tempo: true },
    { titulo: 'Motivos', linhas: R.motivos, cols: ['Motivo', 'Pausas'], fmt: n, tempo: true },
  )
  linhaRanking({ titulo: 'Como os itens voltaram', linhas: R.volta, cols: ['Situação', 'Pausas'], fmt: n }, null)

  // ───────────── ainda pausados (destaque)
  const ativas = dados.pausas.filter((p) => !p.encerrada_em)
  if (ativas.length) {
    if (y > A4.h - 50) {
      doc.addPage()
      y = 24
    }
    fill(COR.pausadoBg)
    doc.roundedRect(M, y - 5, largura, 9, 1.5, 1.5, 'F')
    ink(COR.pausado)
    fonte(10.5, 'bold')
    doc.text(t(`${ativas.length} ${ativas.length === 1 ? 'item continua pausado' : 'itens continuam pausados'} agora`), M + 3, y + 1)
    autoTable(doc, {
      ...estiloTabela,
      startY: y + 6,
      head: [['Item', 'Pausado em', 'Por', 'Motivo', 'Volta prevista', 'Há']],
      body: ativas.map((p) => [t(p.nome || p.alvo_id), dataHora(p.pausado_em), t(p.pausado_por || '-'), t(p.motivo || '-'), p.volta_em ? dataHora(p.volta_em) : 'sem prazo', duracao(p.minTotal)]),
      columnStyles: { 5: { halign: 'right' } },
    })
    y = doc.lastAutoTable.finalY + 10
  }

  // ───────────── detalhamento completo
  if (y > A4.h - 50) {
    doc.addPage()
    y = 24
  }
  titulo(`Todas as pausas do período (${dados.pausas.length})`, y)
  ink(COR.ink3)
  fonte(8)
  doc.text('Da mais recente para a mais antiga. Duração total da pausa, mesmo a parte fora do período.', M, y + 5)
  autoTable(doc, {
    ...estiloTabela,
    startY: y + 8,
    styles: { ...estiloTabela.styles, fontSize: 7.3, cellPadding: { top: 1.6, bottom: 1.6, left: 1.5, right: 1.5 } },
    alternateRowStyles: { fillColor: [250, 251, 252] },
    head: [['Item', 'PDV', 'Pausado em', 'Pausado por', 'Motivo', 'Reativado em', 'Reativado por', 'Duração', 'Situação']],
    body: dados.pausas.map((p) => [
      t((p.nome || p.alvo_id) + (p.tipo === 'opcao' ? ' (complemento)' : '')),
      t(p.codigo_pdv || '-'),
      dataHoraCurta(p.pausado_em) + (p.portal ? '*' : ''),
      t(p.pausado_por || '-'),
      t(p.motivo || '-'),
      p.encerrada_em ? dataHoraCurta(p.encerrada_em) : '-',
      t(p.encerrada_por || '-'),
      duracao(p.minTotal),
      t(comoVoltou(p)),
    ]),
    columnStyles: {
      0: { cellWidth: 38, fontStyle: 'bold' },
      1: { cellWidth: 11 },
      2: { cellWidth: 19 },
      5: { cellWidth: 19 },
      7: { halign: 'right', cellWidth: 14 },
      8: { cellWidth: 22 },
    },
    didParseCell: (c) => {
      if (c.section === 'body' && c.column.index === 8) {
        const ativa = String(c.cell.raw).startsWith('Ainda')
        c.cell.styles.textColor = rgb(ativa ? COR.pausado : COR.ok)
        c.cell.styles.fontStyle = 'bold'
      }
    },
  })
  y = doc.lastAutoTable.finalY + 7

  // ───────────── notas
  const notas = [
    '* Pausa feita fora do painel (no portal/app do iFood ou do 99): a plataforma não informa quem pausou nem a hora exata, então vale a hora em que o painel detectou a mudança.',
    'Tempo fora do cardápio: conta o período em que havia pelo menos um item pausado, sem somar duas vezes itens pausados ao mesmo tempo; pausas ainda ativas contam até agora. A soma item a item aparece à parte.',
  ]
  fonte(7.5)
  const lN = notas.flatMap((x) => doc.splitTextToSize(t(x), largura))
  if (y + lN.length * 3.6 > A4.h - 18) {
    doc.addPage()
    y = 24
  }
  ink(COR.ink3)
  doc.text(lN, M, y)

  // ───────────── faixa no topo das páginas seguintes + rodapé em todas
  const total = doc.getNumberOfPages()
  for (let i = 1; i <= total; i++) {
    doc.setPage(i)
    if (i > 1) {
      fill(corMarca)
      doc.rect(0, 0, A4.w, 11, 'F')
      ink(corSobreMarca)
      fonte(8.5, 'bold')
      doc.text(t(`${nomeMarca} · Relatório de pausas`), M, 7)
      fonte(8.5)
      doc.text(t(`${dados.loja} · ${dados.rotuloPeriodo}`), A4.w - M, 7, { align: 'right' })
    }
    draw(COR.borda)
    doc.setLineWidth(0.2)
    doc.line(M, A4.h - 12, A4.w - M, A4.h - 12)
    ink(COR.ink3)
    fonte(7.5)
    doc.text(t(`${nomeMarca} · ${dados.loja}`), M, A4.h - 7)
    doc.text(`Página ${i} de ${total}`, A4.w - M, A4.h - 7, { align: 'right' })
  }

  const nomeArquivo = `relatorio-pausas_${dados.loja}_${dados.inicio}_a_${dados.fim}.pdf`
    .normalize('NFD')
    .replace(/[\u0300-\u036f]/g, '')
    .replace(/[^\w.-]+/g, '-')
  if (dados.retornarBytes) return doc.output('arraybuffer') // usado em teste, sem baixar
  doc.save(nomeArquivo)
}
