from dataclasses import asdict, dataclass, replace
from pathlib import Path

from .model import Candidate, Conflict, Missing, Request, identifier, integer
from .handover_book.service import Catalog
from .alias_editor.service import compile_index, inspect_query
from .proof_strength.service import distribution, epoch_horizon, validate as validate_signal
from .counter_visibility.service import available, validate as validate_gate
from .claim_choices.service import choose_with_metrics, validate as validate_display
from .pickup_receipts.contracts import RunKey, rolling_funnel
from .pickup_receipts.service import Receipts
from .claim_protocol.service import assess, validate as validate_field
from .claim_paging.book import PageJournal
from .claim_paging.contracts import load_paging_settings, validate_paging
from .claim_paging.service import ClaimPager


@dataclass
class Inquiry:
    request: Request
    release: object
    receipt: RunKey

    def ingest(self, journal):
        window = epoch_horizon(self.release,self.request.at)
        return journal.observations(self.receipt.epoch,window['first_observation'],window['before'])

    def decide(self, stats):
        permitted, filtered = available(self.release,self.request)
        local = replace(self.release,rows=permitted)
        candidates, receipt = inspect_query(local,self.request)
        route, evidence, weights = distribution(local,self.request,candidates,stats)
        checked, field = assess(local,self.request,evidence,route)
        for code in field:
            filtered[code] = field[code]+filtered.get(code,0)
        screen = choose_with_metrics(local,self.request,route,checked)
        certificate = dict(digest=self.release.digest,at=self.request.at,search=receipt,recalled=len(candidates),
                           route=route.lane,experiment=route.experiment,bucket=route.bucket,route_reason=route.reason)
        return dict(screen,**certificate,filtered=filtered,signals=asdict(weights),observation_window=epoch_horizon(local,self.request.at))


class Desk:
    def __init__(self, root):
        directory = Path(root)
        self.catalog = Catalog(directory/'field.db',self.compile)
        self.receipts = Receipts(directory/'service.db')
        self.pages = PageJournal(directory/'pages.db')
        self.pager = ClaimPager(self.catalog, self.pages)

    @staticmethod
    def compile(items, settings, previous, pending):
        for component in [validate_signal,validate_gate,validate_display,validate_field,validate_paging]:
            component(settings)
        return compile_index(items,settings,previous,pending)

    def page_claim(self, body):
        """认领检索入口的批次翻页：返回候选卡页与页码/下一页凭证。"""
        return self.pager.page(body)

    def page(self, body):
        return self.page_claim(body)

    claim_pages = page_claim

    @staticmethod
    def paging_enabled(policy):
        # 策略在发布时已经过 validate_paging 校验；读到异常策略时不改变既有
        # find 裁决路径，由各裁决组件抛出对应的契约错误。
        try:
            return load_paging_settings(policy).pageable
        except ValueError:
            return False

    def find(self, body):
        request = Request.parse(body)
        release = self.catalog.read()
        # 发布策略显式开启 pageable 时，find 即翻页入口；任何带 cursor 的
        # 续页请求也交给批次协议（凭证绑定查询与批次，失效卡逐页复核）。
        if self.paging_enabled(release.policy) or request.cursor:
            return self.pager.page(request, snapshot=release)
        retries = 3
        while retries:
            release = self.catalog.read()
            key = RunKey.build(request,release)
            query = Inquiry(request,release,key)
            outcome = self.receipts.replay(key)
            if outcome is None:
                finding = query.decide(query.ingest(self.receipts))
                outcome = self.receipts.save(query.receipt,finding['route'],finding)
            if self.catalog.read().epoch != key.epoch:
                retries -= 1
                continue
            return outcome
        raise Conflict('CATALOG_MOVED_DURING_REQUEST')

    def status(self):
        opened = self.catalog.read()
        return {'status':'ok',**{name:getattr(opened,name) for name in ('version','epoch','digest')}}

    def activity(self):
        state = self.status()
        return {'head':state,'history':self.catalog.history(),'generation':self.catalog.release_info(state['version']),
                'observations':self.receipts.summary(state['epoch']),'recent':self.receipts.timeline(state['epoch'],0,20)}

    def funnel(self, request):
        latest = self.catalog.read()
        timestamp = integer(request.get('at'),'report cutoff')
        active = integer(request.get('epoch',latest.epoch),'activation')
        return {'epoch':active,'at':timestamp,'windows':rolling_funnel(self.receipts,active,timestamp)}

    def citation(self, patch):
        request = Request.parse(patch)
        book = self.catalog.read()
        current = integer(patch.get('version'),'release version',1)
        if current != book.version:
            raise Conflict('CITATION_GENERATION_EXPIRED')
        accessible, _ = available(book,request)
        doc = identifier(patch.get('document'),'document')
        expected = integer(patch.get('revision'),'document revision',1)
        found = accessible.get(doc)
        if found is None or expected != found['revision']:
            raise Missing('NO_CURRENT_CITATION')
        result, _ = assess(book,request,[Candidate(doc,found,1)],None)
        if not result:
            raise Missing('NO_CURRENT_CITATION')
        span = found['body']
        start = integer(patch.get('start'),'excerpt starts',0,len(span))
        end = integer(patch.get('end'),'excerpt ends',start+1,len(span))
        if self.catalog.read().epoch != book.epoch:
            raise Conflict('CATALOG_MOVED_DURING_REQUEST')
        return {'document':doc,'version':current,'revision':expected,'quote':span[start:end]}
