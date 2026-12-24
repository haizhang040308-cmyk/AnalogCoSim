; ==============================================================================
; pdk_gsgsg_tcoil_v4.il — PDK-Agnostic GSGSG-Aware T-Coil SKILL Generator (v4.1)
; ==============================================================================
; Works on ANY foundry / node PDK (Multi-PDK, GF 45nm SOI, Generic 28nm, 180nm,
; or custom imported PDK) by accepting a PDK DPL (`pdkCfg`):
;   list(nil 'top "met5" 'sec "met4" 'und "E2"
;            'vTop "via4" 'vSec "via3" 'vCut 0.414 'vSp 0.600
;            'grid 0.001 'dub list("M1DUB" ... "ALDUB"))
; ==============================================================================

procedure(coLayGridSnap(val grid)
  let((g)
    g = if(numberp(grid) && grid > 0.0 float(grid) 0.001)
    float(round(val / g)) * g
  )
)

procedure(coLayHollowOctagonSplitRing(cx cy rOut traceW gapHalf grid)
  let((rIn ko ki g)
    cx   = coLayGridSnap(cx grid)
    cy   = coLayGridSnap(cy grid)
    rOut = coLayGridSnap(rOut grid)
    rIn  = coLayGridSnap(max(rOut - traceW 2.5) grid)
    ko   = coLayGridSnap(rOut * 0.41421356 grid)
    ki   = coLayGridSnap(rIn  * 0.41421356 grid)
    g    = coLayGridSnap(max(1.0 min(gapHalf (ki - 0.3))) grid)
    list(
      list(coLayGridSnap(cx - rOut grid) coLayGridSnap(cy + g grid))
      list(coLayGridSnap(cx - rOut grid) coLayGridSnap(cy + ko grid))
      list(coLayGridSnap(cx - ko grid)   coLayGridSnap(cy + rOut grid))
      list(coLayGridSnap(cx + ko grid)   coLayGridSnap(cy + rOut grid))
      list(coLayGridSnap(cx + rOut grid) coLayGridSnap(cy + ko grid))
      list(coLayGridSnap(cx + rOut grid) coLayGridSnap(cy - ko grid))
      list(coLayGridSnap(cx + ko grid)   coLayGridSnap(cy - rOut grid))
      list(coLayGridSnap(cx - ko grid)   coLayGridSnap(cy - rOut grid))
      list(coLayGridSnap(cx - rOut grid) coLayGridSnap(cy - ko grid))
      list(coLayGridSnap(cx - rOut grid) coLayGridSnap(cy - g grid))
      list(coLayGridSnap(cx - rIn grid)  coLayGridSnap(cy - g grid))
      list(coLayGridSnap(cx - rIn grid)  coLayGridSnap(cy - ki grid))
      list(coLayGridSnap(cx - ki grid)   coLayGridSnap(cy - rIn grid))
      list(coLayGridSnap(cx + ki grid)   coLayGridSnap(cy - rIn grid))
      list(coLayGridSnap(cx + rIn grid)  coLayGridSnap(cy - ki grid))
      list(coLayGridSnap(cx + rIn grid)  coLayGridSnap(cy + ki grid))
      list(coLayGridSnap(cx + ki grid)   coLayGridSnap(cy + rIn grid))
      list(coLayGridSnap(cx - ki grid)   coLayGridSnap(cy + rIn grid))
      list(coLayGridSnap(cx - rIn grid)  coLayGridSnap(cy + ki grid))
      list(coLayGridSnap(cx - rIn grid)  coLayGridSnap(cy + g grid))
    )
  )
)

procedure(coLayDrawPdkViaArray(cv viaLayer cx cy nx ny cut sp grid)
  let((pitch totW totH x0 y0 ix iy vx vy)
    pitch = cut + sp
    totW = (nx - 1) * pitch + cut
    totH = (ny - 1) * pitch + cut
    x0 = coLayGridSnap(cx - totW * 0.5 grid)
    y0 = coLayGridSnap(cy - totH * 0.5 grid)
    for(ix 0 (nx - 1)
      for(iy 0 (ny - 1)
        vx = coLayGridSnap(x0 + ix * pitch grid)
        vy = coLayGridSnap(y0 + iy * pitch grid)
        dbCreateRect(cv list(viaLayer "drawing")
          list(list(vx vy) list(coLayGridSnap(vx + cut grid) coLayGridSnap(vy + cut grid))))
      )
    )
  )
)

procedure(coLayDraw45Cpw(cv layer xStart yStart xEnd yEnd traceW grid)
  let((dy absDy sgn xMid pts)
    dy = coLayGridSnap(yEnd - yStart grid)
    absDy = abs(dy)
    sgn = if(xEnd >= xStart 1.0 -1.0)
    xMid = coLayGridSnap(xStart + sgn * absDy grid)
    pts = list(
      list(coLayGridSnap(xStart grid) coLayGridSnap(yStart grid))
      list(xMid coLayGridSnap(yEnd grid))
      list(coLayGridSnap(xEnd grid) coLayGridSnap(yEnd grid))
    )
    dbCreatePath(cv list(layer "drawing") pts coLayGridSnap(traceW grid))
  )
)

procedure(coLayBuildPdkGsgsgTCoil(libName cellName gsgsgPitch padSize yTc odUm traceW l1Ph l2Ph km pdkCfg)
  let((topL secL undL vTop vSec vCut vSp grid dubList cv
       rOut rIn xPad xCoil pnRatio padHalf yList idx py sigY ptsOut ptsIn dubPad)
    topL    = getq(pdkCfg top)  || "met5"
    secL    = getq(pdkCfg sec)  || "met4"
    undL    = getq(pdkCfg und)  || "E2"
    vTop    = getq(pdkCfg vTop) || "via4"
    vSec    = getq(pdkCfg vSec) || "via3"
    vCut    = getq(pdkCfg vCut) || 0.414
    vSp     = getq(pdkCfg vSp)  || 0.600
    grid    = getq(pdkCfg grid) || 0.001
    dubList = getq(pdkCfg dub)  || list("DMEXCL")

    unless(member(round(gsgsgPitch) list(100 125 150))
      error("[AutoIndGen v4.1] Non-standard GSGSG pitch %.1f um rejected (must be 100/125/150 um)!" gsgsgPitch)
    )
    pnRatio = (2.0 * yTc) / max(odUm 1.0)
    when(pnRatio < 2.5
      warn("[AutoIndGen v4.1] P<->N ratio %.2fxOD < 2.5xOD, consider increasing yTc.\n" pnRatio)
    )

    cv = dbOpenCellViewByType(libName cellName "layout" "maskLayout" "w")
    unless(cv
      error("[AutoIndGen v4.1] Cannot open %s/%s/layout for write!" libName cellName)
    )

    padHalf = coLayGridSnap(padSize * 0.5 grid)
    xPad    = 0.0
    xCoil   = coLayGridSnap(padHalf + abs(gsgsgPitch - yTc) + 22.0 + odUm * 0.5 grid)
    rOut    = coLayGridSnap(odUm * 0.5 grid)
    rIn     = coLayGridSnap(max(rOut - traceW 2.5) grid)

    yList = list(2.0 * gsgsgPitch gsgsgPitch 0.0 (-1.0 * gsgsgPitch) (-2.0 * gsgsgPitch))
    idx = 0
    foreach(py yList
      py = coLayGridSnap(py grid)
      dbCreateRect(cv list(topL "drawing")
        list(list(coLayGridSnap(xPad - padHalf grid) coLayGridSnap(py - padHalf grid))
             list(coLayGridSnap(xPad + padHalf grid) coLayGridSnap(py + padHalf grid))))
      dbCreateLabel(cv list(topL "pin") list(xPad py)
        nth(idx list("GND_N2" "PAD_INP" "GND_MID" "PAD_INN" "GND_S2"))
        "centerCenter" "R0" "stick" 3.0)
      idx = idx + 1
    )

    foreach(sigY list(yTc (-1.0 * yTc))
      let((isPos padY tag)
        isPos = (sigY > 0.0)
        padY = if(isPos gsgsgPitch (-1.0 * gsgsgPitch))
        tag = if(isPos "P" "N")

        coLayDraw45Cpw(cv topL coLayGridSnap(xPad + padHalf grid) padY coLayGridSnap(xCoil - rOut grid) sigY traceW grid)

        ptsOut = coLayHollowOctagonSplitRing(xCoil sigY rOut traceW 1.2 grid)
        ptsIn  = coLayHollowOctagonSplitRing(xCoil sigY coLayGridSnap(rOut - 0.4 grid) traceW 1.2 grid)
        dbCreatePolygon(cv list(topL "drawing") ptsOut)
        dbCreatePolygon(cv list(secL "drawing") ptsIn)

        coLayDrawPdkViaArray(cv vTop xCoil (sigY + (if(isPos rOut (-1.0 * rOut)))) 2 2 vCut vSp grid)
        dbCreateLabel(cv list(secL "pin")
          list(xCoil coLayGridSnap(sigY + (if(isPos (rOut + 2.0) (-1.0 * (rOut + 2.0)))) grid))
          sprintf(nil "ESD_TAP_%s" tag) "centerCenter" "R0" "stick" 2.5)

        dbCreateRect(cv list(undL "drawing")
          list(list(coLayGridSnap(xCoil + rIn grid) coLayGridSnap(sigY - traceW * 0.5 grid))
               list(coLayGridSnap(xCoil + rOut + 8.0 grid) coLayGridSnap(sigY + traceW * 0.5 grid))))
        coLayDrawPdkViaArray(cv vSec (xCoil + rOut) sigY 2 2 vCut vSp grid)
        dbCreateLabel(cv list(undL "pin")
          list(coLayGridSnap(xCoil + rOut + 8.0 grid) coLayGridSnap(sigY grid))
          sprintf(nil "CORE_OUT_%s" tag) "centerCenter" "R0" "stick" 2.5)

        dubPad = 6.0
        foreach(dl dubList
          dbCreateRect(cv list(dl "drawing")
            list(list(coLayGridSnap(xCoil - rOut - dubPad grid) coLayGridSnap(sigY - rOut - dubPad grid))
                 list(coLayGridSnap(xCoil + rOut + dubPad grid) coLayGridSnap(sigY + rOut + dubPad grid))))
        )
      )
    )

    dbCreateLabel(cv list("text" "drawing") list(xCoil 0.0)
      sprintf(nil "AutoIndGen_v4.1 [%s/%s] GSGSG=%.0fum L1=%.1fpH L2=%.1fpH km=%.3f"
        topL secL gsgsgPitch l1Ph l2Ph km)
      "centerCenter" "R0" "stick" 2.5)

    dbSave(cv)
    dbClose(cv)
    printf("[AutoIndGen v4.1] Built PDK-driven GSGSG T-Coil %s/%s/layout (%s/%s, Pitch=%.0fum, P-N=%.2fxOD)\n"
      libName cellName topL secL gsgsgPitch pnRatio)
    t
  )
)

printf("[AutoIndGen v4.1] pdk_gsgsg_tcoil_v4.il loaded cleanly (Multi-PDK parameterized).\n")
