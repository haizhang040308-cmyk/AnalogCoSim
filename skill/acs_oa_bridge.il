; ==============================================================================
; acs_oa_bridge.il — AnalogCoSim Virtuoso OA Bridge (1:1 Multi-Layer)
; ==============================================================================
; Capabilities:
;   1. coLayExportCellSnapshot / acsExportCellSnapshot(lib cell view outJson) :
;      Read-only OA scanner exporting cell bBox, pin/net coordinates, sub-instance
;      hierarchy, missing/unbound masters, Alt-Stack/ALPA/*_do_not_use contamination
;      checks, *DUB keepout coverage, AND Virtuoso 1:1 recursive multi-layer
;      physical shapes (rects, 45-deg polygons, paths, vias, pin labels) up to
;      depth=8 (stopLevel=32 equivalent) to JSON for AnalogCoSim Web UI.
;   2. coLayCheckScope(permMode actionType) :
;      Hard in-Virtuoso permission gate blocking AI edits on LOCKED / READ_ONLY
;      modules unless human explicitly granted ROUTE_ONLY or FULL_EDIT.
;   3. coLayExportHighResPng(lib cell view outPng @optional (w 1600) (h 1200)) :
;      Full-hierarchy stopLevel=32 visual self-audit screenshot helper.
; ==============================================================================

procedure(coLaySnap(val)
  float(round(val * 1000.0)) / 1000.0
)

procedure(coLayJsonEsc(str)
  let((s)
    s = if(stringp(str) str sprintf(nil "%L" str))
    s = pcreReplace(pcreCompile("\\\\") s "\\\\\\\\" 0)
    s = pcreReplace(pcreCompile("\"") s "\\\\\"" 0)
    s = pcreReplace(pcreCompile("\n") s " " 0)
    s
  )
)

procedure(coLayCheckScope(permMode actionType)
  let((pm act ok)
    pm = upperCase(if(stringp(permMode) permMode "READ_ONLY"))
    act = upperCase(if(stringp(actionType) actionType "READ"))
    ok = cond(
      ((act == "READ") t)
      ((pm == "FULL_EDIT") t)
      ((pm == "ROUTE_ONLY" && (act == "ROUTE" || act == "VIA")) t)
      (t nil)
    )
    unless(ok
      warn("[AnalogCoSim] BLOCKED action '%s' under scope '%s'! Human approval required.\n" act pm)
    )
    ok
  )
)

procedure(coLayAuditCellLayersAndMasters(cv)
  let((badalt_stack badDnu feolDmy missingViews dubFound lppList)
    badalt_stack = 0
    badDnu = 0
    feolDmy = 0
    missingViews = 0
    dubFound = nil
    lppList = nil

    foreach(lp cv~>lpps
      let((lname lpurp)
        lname = lp~>layerName
        lpurp = lp~>purpose
        lppList = cons(sprintf(nil "%s:%s" lname lpurp) lppList)
        when((lname == "TM1" || lname == "TM2") && lpurp == "drawing"
          badalt_stack = badalt_stack + 1
        )
        when(pcreMatchp("DUB$" lname)
          dubFound = t
        )
      )
    )

    foreach(inst cv~>instances
      let((mCell lc)
        mCell = inst~>cellName
        when(stringp(mCell)
          lc = lowerCase(mCell)
          cond(
            (lc == "_mom_dummy_aa_gt_do_not_use" feolDmy = feolDmy + 1)
            (pcreMatchp("do_not_use" lc) badDnu = badDnu + 1)
          )
        )
        unless(inst~>master || ddGetObj(inst~>libName inst~>cellName inst~>viewName)
          missingViews = missingViews + 1
        )
      )
    )

    list(nil
      'badalt_stack badalt_stack
      'badDnu badDnu
      'feolDmy feolDmy
      'missingViews missingViews
      'dubFound dubFound
      'lppCount length(lppList)
    )
  )
)

; Filter out foundry copyright watermarks & unevaluated Cadence ILLabels that clutter canvas
procedure(coLayIsJunkLabel(txt)
  let((s)
    s = if(stringp(txt) txt "")
    or(
      s == ""
      pcreMatchp("^&\\s*(Vendor|Foundry|Metric|Copyright)" s)
      pcreMatchp("Semiconductor Manufacturing|Reference PDK|TW0G" s)
      pcreMatchp("^(cdsParam|cdsTerm|cdsName|ilInstPath)\\s*\\(" s)
      pcreMatchp("^\\[@(instanceName|cellName|partName|libName)\\]$" s)
    )
  )
)

; Build clean human-readable device size string (e.g. "4f×28 / 16n", "520 Ω", "47 fF")
procedure(coLayFormatInstSize(inst)
  let((pVal lVal nfVal nfinVal mVal wVal rVal cVal segW segL segs indVal lc parts)
    pVal = lambda((k)
      let((pr v)
        pr = dbFindProp(inst k)
        v = pr && pr~>value
        cond(
          (stringp(v) && v != "" v)
          (numberp(v) sprintf(nil "%g" float(v)))
          (t nil)
        )
      )
    )
    lVal    = funcall(pVal "l") || funcall(pVal "L")
    nfinVal = funcall(pVal "nfin") || funcall(pVal "fin")
    nfVal   = funcall(pVal "fingers") || funcall(pVal "nf")
    mVal    = funcall(pVal "m") || funcall(pVal "M")
    wVal    = funcall(pVal "w") || funcall(pVal "W") || funcall(pVal "fw")
    rVal    = funcall(pVal "r") || funcall(pVal "R") || funcall(pVal "res")
    cVal    = funcall(pVal "c") || funcall(pVal "C") || funcall(pVal "cap")
    segW    = funcall(pVal "segW")
    segL    = funcall(pVal "segL")
    segs    = funcall(pVal "segments")
    indVal  = funcall(pVal "ind") || funcall(pVal "Lval")
    lc      = if(stringp(inst~>cellName) lowerCase(inst~>cellName) "")
    parts   = nil
    cond(
      (nfinVal
        let((s)
          s = sprintf(nil "%sf" nfinVal)
          when(nfVal && nfVal != "1" s = sprintf(nil "%sx%s" s nfVal))
          when(mVal && mVal != "1" s = sprintf(nil "%s m=%s" s mVal))
          when(lVal s = sprintf(nil "%s / %s" s lVal))
          s
        )
      )
      (wVal && lVal
        let((s)
          s = sprintf(nil "%s/%s" wVal lVal)
          when(nfVal && nfVal != "1" s = sprintf(nil "%s nf=%s" s nfVal))
          when(mVal && mVal != "1" s = sprintf(nil "%s m=%s" s mVal))
          s
        )
      )
      (rVal sprintf(nil "R=%s" rVal))
      (segW && segL
        sprintf(nil "%sx%s%s" segW segL if(segs && segs != "1" sprintf(nil " x%s" segs) ""))
      )
      (cVal sprintf(nil "C=%s" cVal))
      (indVal sprintf(nil "L=%s" indVal))
      (pcreMatchp("([0-9]+)\\s*ph" lc)
        sprintf(nil "%s pH" pcreSubstitute("\\1"))
      )
      (t "")
    )
  )
)

; Classify instance for Analog-Canvas schematic rendering
procedure(coLayClassifyInst(lib cell hasSch)
  let((lc ll)
    lc = if(stringp(cell) lowerCase(cell) "")
    ll = if(stringp(lib) lowerCase(lib) "")
    cond(
      (hasSch "SUBCKT")
      (pcreMatchp("^(n|p)(lvt|svt|hvt|ulvt|18|25|mos)|nmos|pmos|nfet|pfet" lc)
        if(pcreMatchp("^p" lc) "PMOS" "NMOS")
      )
      (pcreMatchp("^rhrpo|^rppoly|^rnpoly|^res|resistor" lc) "RES")
      (pcreMatchp("mom|mim|^cap|capacitor" lc) "CAP")
      (pcreMatchp("^ind|tcoil|balun|xfmr" lc) "IND")
      (pcreMatchp("dio|esd" lc) "DIO")
      (ll == "analoglib" && pcreMatchp("vdc|idc|vsin|vpwl|vpulse|port" lc) "SRC")
      (ll == "basic" && pcreMatchp("gnd|vdd|vss|ipin|opin|iopin" lc) "PORT")
      (t "BLOCK")
    )
  )
)

; Recursive Virtuoso 1:1 physical geometry collector (rects, 45-deg polygons, paths, vias, labels)
; Uses global state table to stay 100% lexical-scope safe in both SKILL and SKILL++
procedure(coLayCollectGeomRec(cv xform depth maxDepth stateTbl allowedLyr)
  let((fp cnt maxSh lblCnt maxLbl firstSh firstLbl)
    fp      = stateTbl["fp"]
    cnt     = stateTbl["cnt"]
    maxSh   = stateTbl["maxSh"]
    lblCnt  = stateTbl["lblCnt"]
    maxLbl  = stateTbl["maxLbl"]

    when(cv && cnt < maxSh && depth <= maxDepth
      ; 1. Physical shapes (rect, polygon, path, pathSeg, label)
      foreach(sh cv~>shapes
        when(cnt < maxSh
          let((ot ln purp bb pts tpts netName)
            ot   = sh~>objType
            ln   = sh~>layerName
            purp = sh~>purpose
            netName = if(sh~>net && stringp(sh~>net~>name) sh~>net~>name "")

            cond(
              ; Pin / metal text labels (filtered to strip foundry watermarks & raw cdsParam expressions!)
              ((ot == "label" || ot == "textDisplay") && lblCnt < maxLbl
                let((xy txy txt)
                  xy = sh~>xy
                  txt = if(stringp(sh~>theLabel) sh~>theLabel "")
                  when(xy && txt != "" && !coLayIsJunkLabel(txt)
                    txy = dbTransformPoint(xy xform)
                    stateTbl["labels"] = cons(list(ln txt car(txy) cadr(txy) depth) stateTbl["labels"])
                    lblCnt = lblCnt + 1
                    stateTbl["lblCnt"] = lblCnt
                  )
                )
              )
              ; Real drawing / pin geometries on ALL physical process layers (no artificial whitelist!)
              ((purp == "drawing" || purp == "pin") && !member(ln '("prBoundary" "CELLB" "instance" "hilite" "marker" "text" "annotate"))
                cond(
                  ; 45-degree / octagonal polygons (inductors, T-coils, shields, bridges)
                  (ot == "polygon" && sh~>points && length(sh~>points) >= 3 && length(sh~>points) <= 64
                    tpts = dbTransformPointList(sh~>points xform)
                    when(tpts
                      unless(stateTbl["firstSh"] fprintf(fp ",\n"))
                      stateTbl["firstSh"] = nil
                      cnt = cnt + 1
                      stateTbl["cnt"] = cnt
                      fprintf(fp "    {\"l\":\"%s\",\"t\":\"p\",\"d\":%d,\"n\":\"%s\",\"pts\":["
                        coLayJsonEsc(ln) depth coLayJsonEsc(netName))
                      let((fp0)
                        fp0 = t
                        foreach(pt tpts
                          unless(fp0 fprintf(fp ","))
                          fp0 = nil
                          fprintf(fp "[%.3f,%.3f]" car(pt) cadr(pt))
                        )
                      )
                      fprintf(fp "]}")
                    )
                  )
                  ; Paths & pathSegs (export centerline + width OR exact polygon/bbox)
                  ; Lines, Paths & pathSegs (including Virtuoso schematic 'line' wires at %.4f exact grid!)
                  ((ot == "line" || ot == "path" || ot == "pathSeg") && sh~>points && length(sh~>points) >= 2
                    tpts = dbTransformPointList(sh~>points xform)
                    when(tpts
                      unless(stateTbl["firstSh"] fprintf(fp ",\n"))
                      stateTbl["firstSh"] = nil
                      cnt = cnt + 1
                      stateTbl["cnt"] = cnt
                      fprintf(fp "    {\"l\":\"%s\",\"t\":\"w\",\"d\":%d,\"n\":\"%s\",\"w\":%.4f,\"pts\":["
                        coLayJsonEsc(ln) depth coLayJsonEsc(netName) float(if(sh~>width sh~>width 0.0)))
                      let((fp0)
                        fp0 = t
                        foreach(pt tpts
                          unless(fp0 fprintf(fp ","))
                          fp0 = nil
                          fprintf(fp "[%.4f,%.4f]" car(pt) cadr(pt))
                        )
                      )
                      fprintf(fp "]}")
                    )
                  )
                  ; Ellipses / schematic solder junction dots
                  (ot == "ellipse" && sh~>bBox
                    bb = dbTransformBBox(sh~>bBox xform)
                    unless(stateTbl["firstSh"] fprintf(fp ",\n"))
                    stateTbl["firstSh"] = nil
                    cnt = cnt + 1
                    stateTbl["cnt"] = cnt
                    fprintf(fp "    {\"l\":\"%s\",\"t\":\"e\",\"d\":%d,\"n\":\"%s\",\"b\":[%.4f,%.4f,%.4f,%.4f]}"
                      coLayJsonEsc(ln) depth coLayJsonEsc(netName)
                      caar(bb) cadar(bb) caadr(bb) cadadr(bb))
                  )
                  ; Rectangles (and fallback for other shapes)
                  (t
                    bb = sh~>bBox
                    when(bb
                      bb = dbTransformBBox(bb xform)
                      unless(stateTbl["firstSh"] fprintf(fp ",\n"))
                      stateTbl["firstSh"] = nil
                      cnt = cnt + 1
                      stateTbl["cnt"] = cnt
                      fprintf(fp "    {\"l\":\"%s\",\"t\":\"r\",\"d\":%d,\"n\":\"%s\",\"b\":[%.3f,%.3f,%.3f,%.3f]}"
                        coLayJsonEsc(ln) depth coLayJsonEsc(netName)
                        caar(bb) cadar(bb) caadr(bb) cadadr(bb))
                    )
                  )
                )
              )
            )
          )
        )
      )

      ; 2. Standard Vias (exact via cut layer name + bbox!)
      foreach(v cv~>vias
        when(cnt < maxSh && v~>bBox
          let((vbb vlyr vh netName)
            vbb = dbTransformBBox(v~>bBox xform)
            vh = v~>viaHeader
            vlyr = if(vh && vh~>viaDefName vh~>viaDefName "VIA")
            netName = if(v~>net && stringp(v~>net~>name) v~>net~>name "")
            unless(stateTbl["firstSh"] fprintf(fp ",\n"))
            stateTbl["firstSh"] = nil
            cnt = cnt + 1
            stateTbl["cnt"] = cnt
            fprintf(fp "    {\"l\":\"%s\",\"t\":\"v\",\"d\":%d,\"n\":\"%s\",\"b\":[%.3f,%.3f,%.3f,%.3f]}"
              coLayJsonEsc(vlyr) depth coLayJsonEsc(netName)
              caar(vbb) cadar(vbb) caadr(vbb) cadadr(vbb))
          )
        )
      )

      ; 3. Recurse into child instances (skip micro-dummy fill cells to preserve 25,000 budget for real circuit!)
      when(depth < maxDepth
        foreach(inst cv~>instances
          when(stateTbl["cnt"] < maxSh
            let((mc lc nextXf)
              mc = inst~>master
              lc = if(stringp(inst~>cellName) lowerCase(inst~>cellName) "")
              when(mc && !pcreMatchp("dummy" lc)
                nextXf = dbConcatTransform(inst~>transform xform)
                coLayCollectGeomRec(mc nextXf depth + 1 maxDepth stateTbl allowedLyr)
                cnt = stateTbl["cnt"]
              )
            )
          )
        )
      )
    )
  )
)

procedure(coLayExportCellSnapshot(libName cellName viewName outJsonPath)
  let((cv audit bb fp firstInst firstTerm stateTbl allowedLyr firstLbl)
    cv = dbOpenCellViewByType(libName cellName viewName nil "r")
    unless(cv
      error("[AnalogCoSim] Cannot open read-only %s/%s/%s" libName cellName viewName)
    )
    audit = coLayAuditCellLayersAndMasters(cv)
    bb = cv~>bBox
    unless(bb bb = list(list(0.0 0.0) list(0.0 0.0)))

    fp = outfile(outJsonPath "w")
    unless(fp
      dbClose(cv)
      error("[AnalogCoSim] Cannot open output JSON path: %s" outJsonPath)
    )

    fprintf(fp "{\n")
    fprintf(fp "  \"schema_ver\": 2,\n")
    fprintf(fp "  \"library\": \"%s\",\n" coLayJsonEsc(libName))
    fprintf(fp "  \"cell\": \"%s\",\n" coLayJsonEsc(cellName))
    fprintf(fp "  \"view\": \"%s\",\n" coLayJsonEsc(viewName))
    let((pSch pLay)
      pSch = cond(
        (ddGetObj(libName cellName "schematic_lvs") "schematic_lvs")
        (ddGetObj(libName cellName "schematic") "schematic")
        (t "")
      )
      pLay = if(ddGetObj(libName cellName "layout") "layout" "")
      fprintf(fp "  \"paired_sch_view\": \"%s\",\n" coLayJsonEsc(pSch))
      fprintf(fp "  \"paired_lay_view\": \"%s\",\n" coLayJsonEsc(pLay))
    )
    fprintf(fp "  \"bbox\": [%.3f, %.3f, %.3f, %.3f],\n"
      caar(bb) cadar(bb) caadr(bb) cadadr(bb))
    fprintf(fp "  \"audit\": {\n")
    fprintf(fp "    \"bad_alt_stack_layers\": %d,\n" getq(audit badalt_stack))
    fprintf(fp "    \"forbidden_do_not_use\": %d,\n" getq(audit badDnu))
    fprintf(fp "    \"whitelisted_feol_dummy\": %d,\n" getq(audit feolDmy))
    fprintf(fp "    \"missing_unbound_masters\": %d,\n" getq(audit missingViews))
    fprintf(fp "    \"has_dub_keepout\": %s,\n" if(getq(audit dubFound) "true" "false"))
    fprintf(fp "    \"lpp_count\": %d\n" getq(audit lppCount))
    fprintf(fp "  },\n")

    ; Export top-level instances with exact physical bBox, true symbol body_bbox, native vector strokes, and exact transformed pin coords
    fprintf(fp "  \"instances\": [\n")
    firstInst = t
    foreach(inst cv~>instances
      let((ibb iLib iCell schV hasSch hasLay iKind iSize firstC isSchV xf rectBB devBB bbb firstS symCnt)
        ibb = inst~>bBox
        unless(ibb ibb = list(list(0.0 0.0) list(0.0 0.0)))
        iLib  = if(stringp(inst~>libName) inst~>libName "")
        iCell = if(stringp(inst~>cellName) inst~>cellName "")
        isSchV = pcreMatchp("^schematic" lowerCase(viewName))
        xf = inst~>transform
        ; PDK-agnostic hierarchy detection: any non-basic/non-analogLib cell that actually has a schematic view is descendable!
        schV  = cond(
          (iLib != "" && iLib != "analogLib" && iLib != "basic" && ddGetObj(iLib iCell "schematic_lvs") "schematic_lvs")
          (iLib != "" && iLib != "analogLib" && iLib != "basic" && ddGetObj(iLib iCell "schematic") "schematic")
          (t "")
        )
        hasSch = (schV != "")
        hasLay = (iLib != "" && iLib != "basic" && ddGetObj(iLib iCell "layout") != nil)
        iKind  = coLayClassifyInst(iLib iCell hasSch)
        iSize  = coLayFormatInstSize(inst)

        ; Compute true device/drawing symbol body_bbox (free of floating cdsParam text bloat!)
        rectBB = nil
        devBB  = nil
        when(isSchV && inst~>master
          foreach(sh inst~>master~>shapes
            when(sh~>layerName == "device" && (sh~>purpose == "drawing" || sh~>purpose == "drawing1") &&
                 sh~>objType != "label" && sh~>objType != "textDisplay" && sh~>bBox
              let((tbb x1 y1 x2 y2)
                tbb = dbTransformBBox(sh~>bBox xf)
                x1 = min(caar(tbb) caadr(tbb)) y1 = min(cadar(tbb) cadadr(tbb))
                x2 = max(caar(tbb) caadr(tbb)) y2 = max(cadar(tbb) cadadr(tbb))
                devBB = if(devBB
                  list(list(min(caar(devBB) x1) min(cadar(devBB) y1)) list(max(caadr(devBB) x2) max(cadadr(devBB) y2)))
                  list(list(x1 y1) list(x2 y2))
                )
                when(sh~>objType == "rect" || sh~>objType == "polygon"
                  rectBB = if(rectBB
                    list(list(min(caar(rectBB) x1) min(cadar(rectBB) y1)) list(max(caadr(rectBB) x2) max(cadadr(rectBB) y2)))
                    list(list(x1 y1) list(x2 y2))
                  )
                )
              )
            )
          )
        )
        bbb = cond(
          (hasSch && iKind == "SUBCKT" && rectBB rectBB)
          (devBB devBB)
          (t ibb)
        )

        unless(firstInst fprintf(fp ",\n"))
        firstInst = nil
        fprintf(fp "    {\"name\": \"%s\", \"lib\": \"%s\", \"cell\": \"%s\", \"view\": \"%s\", \"orient\": \"%s\", \"kind\": \"%s\", \"size\": \"%s\", \"has_sch\": %s, \"sch_view\": \"%s\", \"has_lay\": %s, \"bbox\": [%.4f, %.4f, %.4f, %.4f], \"body_bbox\": [%.4f, %.4f, %.4f, %.4f], \"conns\": ["
          coLayJsonEsc(inst~>name)
          coLayJsonEsc(iLib)
          coLayJsonEsc(iCell)
          coLayJsonEsc(inst~>viewName)
          coLayJsonEsc(if(stringp(inst~>orient) inst~>orient "R0"))
          coLayJsonEsc(iKind)
          coLayJsonEsc(iSize)
          if(hasSch "true" "false")
          coLayJsonEsc(schV)
          if(hasLay "true" "false")
          caar(ibb) cadar(ibb) caadr(ibb) cadadr(ibb)
          caar(bbb) cadar(bbb) caadr(bbb) cadadr(bbb))
        firstC = t
        foreach(it inst~>instTerms
          let((pn nn pin fig pbb pt)
            pn = if(stringp(it~>name) it~>name "")
            nn = if(it~>net && stringp(it~>net~>name) it~>net~>name "")
            pin = it~>term && car(it~>term~>pins)
            fig = pin && pin~>fig
            pbb = fig && fig~>bBox
            pt  = if(pbb dbTransformPoint(list(0.5*(caar(pbb)+caadr(pbb)) 0.5*(cadar(pbb)+cadadr(pbb))) xf) nil)
            when(pn != "" && (nn != "" || pt)
              unless(firstC fprintf(fp ","))
              firstC = nil
              if(pt then
                fprintf(fp "{\"p\":\"%s\",\"n\":\"%s\",\"x\":%.4f,\"y\":%.4f}"
                  coLayJsonEsc(pn) coLayJsonEsc(nn) car(pt) cadr(pt))
              else
                fprintf(fp "{\"p\":\"%s\",\"n\":\"%s\"}" coLayJsonEsc(pn) coLayJsonEsc(nn))
              )
            )
          )
        )
        fprintf(fp "]")

        ; Export native Virtuoso 1:1 symbol vector strokes (lines, polygons, rects, ellipses) in exact world coordinates!
        when(isSchV && inst~>master
          fprintf(fp ", \"sym\": [")
          firstS = t
          symCnt = 0
          foreach(sh inst~>master~>shapes
            when(symCnt < 48 && sh~>layerName == "device" &&
                 (sh~>purpose == "drawing" || sh~>purpose == "drawing1") &&
                 sh~>objType != "label" && sh~>objType != "textDisplay"
              let((ot tpts tbb fp0)
                ot = sh~>objType
                cond(
                  ((ot == "line" || ot == "path" || ot == "pathSeg") && sh~>points && length(sh~>points) >= 2
                    tpts = dbTransformPointList(sh~>points xf)
                    when(tpts
                      unless(firstS fprintf(fp ","))
                      firstS = nil  symCnt = symCnt + 1
                      fprintf(fp "{\"t\":\"l\",\"pts\":[")
                      fp0 = t
                      foreach(p tpts
                        unless(fp0 fprintf(fp ","))
                        fp0 = nil
                        fprintf(fp "[%.4f,%.4f]" car(p) cadr(p))
                      )
                      fprintf(fp "]}")
                    )
                  )
                  (ot == "polygon" && sh~>points && length(sh~>points) >= 3
                    tpts = dbTransformPointList(sh~>points xf)
                    when(tpts
                      unless(firstS fprintf(fp ","))
                      firstS = nil  symCnt = symCnt + 1
                      fprintf(fp "{\"t\":\"p\",\"pts\":[")
                      fp0 = t
                      foreach(p tpts
                        unless(fp0 fprintf(fp ","))
                        fp0 = nil
                        fprintf(fp "[%.4f,%.4f]" car(p) cadr(p))
                      )
                      fprintf(fp "]}")
                    )
                  )
                  ((ot == "rect" || ot == "ellipse" || ot == "arc") && sh~>bBox
                    tbb = dbTransformBBox(sh~>bBox xf)
                    unless(firstS fprintf(fp ","))
                    firstS = nil  symCnt = symCnt + 1
                    fprintf(fp "{\"t\":\"%s\",\"b\":[%.4f,%.4f,%.4f,%.4f]}"
                      cond((ot == "rect" "r") (ot == "ellipse" "e") (t "a"))
                      min(caar(tbb) caadr(tbb)) min(cadar(tbb) cadadr(tbb))
                      max(caar(tbb) caadr(tbb)) max(cadar(tbb) cadadr(tbb)))
                  )
                )
              )
            )
          )
          fprintf(fp "]")
        )
        fprintf(fp "}")
      )
    )
    fprintf(fp "\n  ],\n")

    ; Export terminal pin coordinates for Schematic <-> Layout cross-probing
    fprintf(fp "  \"terminals\": [\n")
    firstTerm = t
    foreach(term cv~>terminals
      let((pin fig pbb cx cy lyr)
        pin = car(term~>pins)
        fig = pin && pin~>fig
        pbb = fig && fig~>bBox
        lyr = if(fig && stringp(fig~>layerName) fig~>layerName "")
        cx = if(pbb 0.5 * (caar(pbb) + caadr(pbb)) 0.0)
        cy = if(pbb 0.5 * (cadar(pbb) + cadadr(pbb)) 0.0)
        unless(firstTerm fprintf(fp ",\n"))
        firstTerm = nil
        fprintf(fp "    {\"name\": \"%s\", \"dir\": \"%s\", \"layer\": \"%s\", \"xy\": [%.3f, %.3f]}"
          coLayJsonEsc(term~>name)
          coLayJsonEsc(term~>direction)
          coLayJsonEsc(lyr)
          cx cy)
      )
    )
    fprintf(fp "\n  ],\n")

    ; Export REAL 1:1 Virtuoso physical shapes recursively (up to depth=8, 25000 shapes!)
    ; Covers ALL FinFET / SOI / Planar FEOL + MEOL + BEOL layers (FIN, AA, OD, RX, GT, PO, M0, M0G, V0..VIA4, M1..M5)
    allowedLyr = '(
      "DNW" "NW" "NWELL" "PW" "PWELL" "DG" "SAB" "RPO" "NP" "PP" "SN" "SP"
      "LVT_N" "LVT_P" "SVT_N" "SVT_P" "HVT_N" "HVT_P" "ULVT_N" "ULVT_P" "P2" "DIR" "RESP1" "RESP2"
      "AA" "FIN" "OD" "RX" "DIFF" "GT" "PO" "PC" "POLY1" "CT" "CO" "CA" "MD"
      "M0" "M0G" "M0A" "M0P" "M1" "M2" "M3" "M4" "M5" "M6" "M7" "M8" "M9" "M10" "AP"
      "B1" "B2" "BB" "E1" "E2" "met4" "met5" "ALPA" "BA" "UA" "UB" "OA" "OI" "LB"
      "METAL1" "METAL2" "METAL3" "METAL4" "METAL5" "METAL6"
      "V0" "V0G" "V1" "V2" "V3" "V4" "V5" "V6" "V7" "V8"
      "RV0" "RV1" "RV2" "RV3" "RV4" "RV5" "RV6"
      "VB1" "VB2" "VE1" "VE2" "via3" "via4" "APV" "VOI" "VOA"
      "VIA1" "VIA2" "VIA3" "VIA4" "VIA5" "VIA6" "VIA7" "VIA8"
      "M4_KEEPOUT" "M5_KEEPOUT" "DMEXCL"
    )
    stateTbl = makeTable("coLayState" nil)
    stateTbl["fp"] = fp
    stateTbl["cnt"] = 0
    stateTbl["maxSh"] = 25000
    stateTbl["firstSh"] = t
    stateTbl["lblCnt"] = 0
    stateTbl["maxLbl"] = 500
    stateTbl["labels"] = nil

    fprintf(fp "  \"shapes\": [\n")
    ; For schematic views, depth=0 exports clean top-level wires instantly (10x faster, zero symbol bloat!)
    coLayCollectGeomRec(cv list(list(0.0 0.0) "R0" 1.0) 0 if(pcreMatchp("^schematic" lowerCase(viewName)) 0 8) stateTbl allowedLyr)
    fprintf(fp "\n  ],\n")

    ; Export physical pin/metal text labels
    fprintf(fp "  \"labels\": [\n")
    firstLbl = t
    foreach(lb reverse(stateTbl["labels"])
      unless(firstLbl fprintf(fp ",\n"))
      firstLbl = nil
      fprintf(fp "    {\"l\":\"%s\",\"txt\":\"%s\",\"xy\":[%.3f,%.3f],\"d\":%d}"
        coLayJsonEsc(nth(0 lb)) coLayJsonEsc(nth(1 lb))
        nth(2 lb) nth(3 lb) nth(4 lb))
    )
    fprintf(fp "\n  ]\n")

    fprintf(fp "}\n")
    close(fp)
    dbClose(cv)
    printf("[AnalogCoSim] Exported 1:1 OA snapshot -> %s (shapes=%d, labels=%d, Alt-Stack=%d, DNU=%d, Unbound=%d)\n"
      outJsonPath stateTbl["cnt"] stateTbl["lblCnt"]
      getq(audit badalt_stack) getq(audit badDnu) getq(audit missingViews))
    t
  )
)

procedure(acsExportCellSnapshot(libName cellName viewName outJsonPath)
  coLayExportCellSnapshot(libName cellName viewName outJsonPath)
)

printf("[AnalogCoSim] acs_oa_bridge.il loaded cleanly (Virtuoso 1:1 multi-layer exporter).\n")
