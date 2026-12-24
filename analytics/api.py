"""Shared authenticated read selectors for JSON, release pages and optional MCP."""
import os
from uuid import UUID

from django.contrib.auth.decorators import login_required
from django.core.exceptions import ValidationError
from django.core.paginator import Paginator
from django.http import Http404
from django.shortcuts import render
from django.views.decorators.http import require_GET
from rest_framework.renderers import JSONRenderer
from rest_framework.response import Response
from rest_framework.views import APIView

from portal.access import artist_for
from portal.views import context
from .reporting import select, SECTIONS


def query(user, artist_id, section, params):
    try:
        data = select(user, artist_id, section, params)
        if isinstance(data,list):
            page = Paginator(data,50).get_page(params.get("page",1))
            return {"results":list(page), "pages":page.paginator.num_pages,"page":page.number}
        return data
    except (ValueError,TypeError,ValidationError):
        raise Http404 from None


class Reports(APIView):
    def get(self, request, artist_id, section):
        return Response(query(request.user, artist_id, section, request.query_params))


class MCP(APIView):
    """Stateless JSON responses. Session authentication and normal CSRF checks."""
    def post(self, request):
        if os.getenv("REPORT_MCP_ENABLED")!="1":
            raise Http404
        body = request.data
        if not isinstance(body,dict) or body.get("jsonrpc")!="2.0":
            return Response(status=400)
        method = body.get("method")
        envelope = {"jsonrpc":"2.0","id":body.get("id")}
        if method=="initialize":
            result = {"protocolVersion":"2025-03-26","capabilities":{"tools":{}},
                      "serverInfo":{"name":"Bounced private reports","version":"1"}}
        elif method=="notifications/initialized":
            return Response(status=202)
        elif method=="tools/list":
            result = {"tools":[{"name":"report","description":"Read one authorized artist report",
                "annotations":{"readOnlyHint":True}, "inputSchema":{"type":"object","properties":{
                    "artist":{"type":"string"},"section":{"enum":list(SECTIONS)},
                    **{k:{"type":"string"} for k in ("release","page","since","until","baseline")}},
                    "required":["artist","section"],"additionalProperties":False}}]}
        elif method=="tools/call" and isinstance(body.get("params"),dict) and body["params"].get("name")=="report":
            args = body["params"].get("arguments")
            if not isinstance(args,dict) or not all(isinstance(v,str) for v in args.values()):
                return Response(status=400)
            try:
                pk = UUID(args["artist"])
            except (KeyError,ValueError):
                raise Http404 from None
            data = query(request.user,pk,args.get("section"),args)
            result = {"content":[{"type":"text","text":JSONRenderer().render(data).decode()}]}
        else:
            return Response({**envelope,"error":{"code":-32601,"message":"Method unavailable"}})
        return Response({**envelope,"result":result})


@login_required
@require_GET
def release(request, artist_id, object_id):
    artist = artist_for(request.user,artist_id)
    data = query(request.user,artist.pk,"releases",{"release":object_id,"baseline":request.GET.get("baseline",7)})
    return render(request,"portal/release_report.html",context(request,artist,report=data))
