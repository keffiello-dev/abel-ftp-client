import posixpath
from dataclasses import dataclass

@dataclass(frozen=True)
class SearchFilters:
    name:str=""
    kind:str="any"
    min_size:int|None=None
    max_size:int|None=None
    after:float|None=None
    before:float|None=None
    def matches(self,entry):
        return (self.name.casefold() in entry.name.casefold() and not entry.is_link and (self.kind=="any" or (self.kind=="directory")==entry.is_dir) and (self.min_size is None or entry.size>=self.min_size) and (self.max_size is None or entry.size<=self.max_size) and (self.after is None or entry.modified is not None and entry.modified>=self.after) and (self.before is None or entry.modified is not None and entry.modified<=self.before))
from .transfers import safe_name,Cancelled

def search_remote(adapter,root,query,cancel,limit=10000,progress=lambda p:None,*,filters=None,on_hit=None):
    filters=filters or SearchFilters()
    if filters.kind not in ("any","file","directory") or not 1<=limit<=10000:raise ValueError("Ongeldige zoeklimiet of typefilter.")
    results=[];seen=0;limited=False
    def visit(path,depth):
        nonlocal seen,limited
        if cancel.is_set():raise Cancelled()
        if depth>=64:raise ValueError('Zoekmap is te diep.')
        for entry in adapter.list(path):
            if cancel.is_set():raise Cancelled()
            if len(results)>=limit:limited=True;return
            seen+=1;safe_name(entry.name);full=posixpath.join(path,entry.name);progress(f'{seen} items gecontroleerd • {full}')
            if query.casefold() in entry.name.casefold() and filters.matches(entry):
                results.append((full,entry))
                if on_hit:on_hit(full,entry)
            if entry.is_dir and not entry.is_link:visit(full,depth+1)
            if limited:return
    visit(root,0);return results,limited
