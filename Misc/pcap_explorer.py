#!/usr/bin/env python3
"""Offline, lazy PCAP explorer. Requires tshark; capinfos/strings optional."""
import argparse, collections, csv, hashlib, os, re, shutil, subprocess, sys, tempfile
from pathlib import Path

csv.field_size_limit(256 * 1024 * 1024)

PROFILES = {'dns':'dns.qry.name dns.a dns.aaaa dns.cname', 'http':'http.host http.request.method http.request.uri http.response.code http.user_agent', 'tls':'tls.handshake.extensions_server_name tls.handshake.type tls.record.version', 'bittorrent':'bittorrent.info_hash bittorrent.peer_id', 'bt-dht':'udp.payload', 'smb2':'smb2.filename smb2.cmd', 'ftp':'ftp.request.command ftp.request.arg', 'smtp':'smtp.req.command smtp.req.parameter', 'arp':'arp.src.proto_ipv4 arp.dst.proto_ipv4', 'icmp':'icmp.type data.data', 'data':'data.data'}


def torrent_artifacts(raw):
    """Extract bounded candidate fields from a single UDP payload."""
    hashes = {m[1].hex() for m in re.finditer(rb'9:info_hash20:(.{20})', raw, re.S)}
    names = set()
    for m in re.finditer(rb'4:name([0-9]{1,6}):', raw):
        n = int(m[1]); end = m.end() + n
        if 0 < n <= 4096 and end <= len(raw):
            names.add(raw[m.end():end].decode('utf-8', 'backslashreplace'))
    queries = {next(g for g in m.groups() if g).decode('ascii') for m in re.finditer(rb'1:q(?:9:(find_node|get_peers)|13:(announce_peer)|4:(ping))', raw)}
    return hashes, names, queries

import sqlite3, base64, urllib.parse
SIGNATURES = {
    'ZIP': b'PK\x03\x04', 'PDF': b'%PDF-', 'ELF': b'\x7fELF',
    'PNG': b'\x89PNG\r\n\x1a\n', 'JPEG': b'\xff\xd8\xff',
    'GIF': b'GIF89a', 'GIF87': b'GIF87a', 'GZIP': b'\x1f\x8b\x08',
    'RAR': b'Rar!\x1a\x07', '7ZIP': b'7z\xbc\xaf\x27\x1c',
    'PE candidate': b'MZ', 'SQLite': b'SQLite format 3\x00',
    'SSH': b'SSH-2.0-', 'SMB2': b'\xfeSMB', 'SMB1': b'\xffSMB',
    'BitTorrent handshake': b'\x13BitTorrent protocol',
}
PATTERNS = {
    'URL': rb'https?://[^\x00-\x20<>"\x7f-\xff]{3,512}',
    'Email': rb'[A-Za-z0-9._%+-]{1,64}@[A-Za-z0-9.-]{1,253}\.[A-Za-z]{2,24}',
    'Flag': rb'(?:academy|picoCTF|HTB|flag|CTF)\{[ -~]{1,200}?\}',
    'HTTP header': rb'(?:Host|User-Agent|Authorization|Cookie|Content-Type|Location):[ \t]*[^\r\n\x00]{1,512}',
    'HTTP request': rb'(?:GET|POST|PUT|DELETE|HEAD|PATCH|OPTIONS) /[ -~]{0,512} HTTP/1\.[01]',
    'HTTP response': rb'HTTP/1\.[01] [0-9]{3}[^\r\n]{0,100}',
    'Secret keyword': rb'(?:password|passwd|secret|token|api[_-]?key)[ \t]*[:=][ \t]*[ -~]{1,160}',
    'Domain candidate': rb'(?<![\w.-])(?:[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?\.)+(?:com|org|net|edu|gov|io|local|info|co|uk)(?![\w.-])',
    'Hex hash candidate': rb'(?<![0-9a-fA-F])(?:[0-9a-fA-F]{64}|[0-9a-fA-F]{40}|[0-9a-fA-F]{32})(?![0-9a-fA-F])',
    'XML candidate': rb'<\?xml[^>]{0,300}>',
    'JSON candidate': rb'\{\s*"[^"\r\n]{1,80}"\s*:',
}
PATTERNS = {k: re.compile(v,re.I) for k,v in PATTERNS.items()}
B64 = re.compile(rb'(?<![A-Za-z0-9+/])[A-Za-z0-9+/]{12,1024}={0,2}(?![A-Za-z0-9+/=])')
HEX = re.compile(rb'(?<![0-9a-fA-F])[0-9a-fA-F]{16,1024}(?![0-9a-fA-F])')
PERCENT = re.compile(rb'(?:%[0-9a-fA-F]{2}){3,128}')

def printable(b):
    return bool(b) and all(x in (9,10,13) or 32<=x<127 for x in b)

def discover(raw):
    for kind, magic in SIGNATURES.items():
        start=0
        while True:
            pos=raw.find(magic,start)
            if pos<0: break
            start=pos+len(magic)
            if kind=='PE candidate' and pos!=0: continue
            yield kind, pos, magic.hex(), ''
    for kind,rx in PATTERNS.items():
        for m in rx.finditer(raw): yield kind,m.start(),m[0].decode('ascii','backslashreplace'),''
    for m in re.finditer(rb'9:info_hash20:(.{20})',raw,re.S):
        yield 'Torrent info hash',m.start(1),m[1].hex(),''
    for m in re.finditer(rb'\x13BitTorrent protocol.{8}(.{20})',raw,re.S):
        yield 'Torrent info hash',m.start(1),m[1].hex(),''
    for m in re.finditer(rb'4:name([0-9]{1,5}):',raw):
        n=int(m[1]); end=m.end()+n
        if 0<n<=4096 and end<=len(raw): yield 'Bencoded name',m.end(),raw[m.end():end].decode('utf8','backslashreplace'),''
    for rx,kind,decode in [(B64,'Base64',lambda b:base64.b64decode(b+b'='*(-len(b)%4),validate=True)),(HEX,'Hex',lambda b:bytes.fromhex(b.decode())),(PERCENT,'URL encoding',urllib.parse.unquote_to_bytes)]:
        for m in rx.finditer(raw):
            try: decoded=decode(m[0])
            except (ValueError,TypeError): continue
            if len(decoded)>=4 and printable(decoded): yield kind,m.start(),m[0].decode(),decoded.decode('ascii')

import struct

def usb_records(path):
    with open(path,'rb') as f:
        h=f.read(24)
        endian={b'\xd4\xc3\xb2\xa1':'<',b'\xa1\xb2\xc3\xd4':'>',b'\x4d\x3c\xb2\xa1':'<',b'\xa1\xb2\x3c\x4d':'>'}.get(h[:4])
        if not endian or len(h)!=24 or struct.unpack_from(endian+'I',h,20)[0]&0xffff!=249:
            raise ValueError('USB module currently supports classic PCAP with USBPcap link type 249 only')
        n=0
        while hdr:=f.read(16):
            if len(hdr)!=16: raise ValueError('Truncated packet header')
            size=struct.unpack(endian+'IIII',hdr)[2]
            if size>64*1024*1024: raise ValueError('Invalid capture length')
            b=f.read(size); n+=1
            if len(b)!=size: raise ValueError('Truncated packet')
            if len(b)<27: continue
            hl,irp,status,fn,info,bus,dev,ep,tr,dl=struct.unpack_from('<HQIHBHHBBI',b)
            if not 27<=hl<=len(b): continue
            yield n,bus,dev,ep,tr,info,status,irp,b[hl:hl+dl]

def hid_layout(data):
    """Parse HID short items into bit fields; retain report type and ID."""
    g={}; stack=[]; local={}; offsets=collections.defaultdict(int); fields=[]; i=0
    while i<len(data):
        b=data[i]; i+=1
        if b==254:
            if i+2>len(data): break
            i+=2+data[i]; continue
        size=(0,1,2,4)[b&3]; typ=(b>>2)&3; tag=b>>4
        if i+size>len(data): break
        raw=data[i:i+size]; i+=size; v=int.from_bytes(raw,'little')
        if typ==1:
            if tag==10: stack.append(g.copy())
            elif tag==11 and stack: g=stack.pop()
            else: g[tag]=int.from_bytes(raw,'little',signed=True) if tag==1 or (tag==2 and g.get(1,0)<0) else v
        elif typ==2: local.setdefault(tag,[]).append(v)
        elif typ==0:
            if tag in (8,9,11):
                key=({8:'Input',9:'Output',11:'Feature'}[tag],g.get(8,0)); bits=g.get(7,0); count=g.get(9,0)
                if bits*count>1048576: raise ValueError('Unreasonable HID report size')
                fields.append((key[0],key[1],offsets[key]+(8 if key[1] else 0),bits,count,g.get(0,0),local.copy(),g.get(1,0),g.get(2,0),v))
                offsets[key]+=bits*count
            local={}
    return fields


def mouse_svg(rows,dest,button,xoff,yoff,size=1,absolute=False,mask=1,endian='little'):
    x=y=0; lines=[]; prev_down=False; previous=None
    for n,p in rows:
        if len(p)<max(button+1,xoff+size,yoff+size): continue
        dx=int.from_bytes(p[xoff:xoff+size],endian,signed=not absolute)
        dy=int.from_bytes(p[yoff:yoff+size],endian,signed=not absolute)
        old=(x,y); x,y=(dx,dy) if absolute else (x+dx,y+dy)
        down=bool(p[button]&mask)
        if down: lines.append((old if not absolute or prev_down else (x,y),(x,y)))
        prev_down=down
    if not lines: print('No button-down reports; no image written'); return
    pts=[p for line in lines for p in line]; a=min(x for x,y in pts)-5; b=min(y for x,y in pts)-5
    w=max(x for x,y in pts)-a+5; h=max(y for x,y in pts)-b+5
    scale=min(1,1600/max(w,h)); width=max(1,round(w*scale)); height=max(1,round(h*scale))
    if max(w,h)/min(w,h)>50: print('WARNING: extreme aspect ratio; verify report layout')
    dest.write_text(f'<svg xmlns="http://www.w3.org/2000/svg" width="{width}" height="{height}" viewBox="{a} {b} {w} {h}"><rect x="{a}" y="{b}" width="{w}" height="{h}" fill="white"/>'+''.join(f'<line x1="{x}" y1="{y}" x2="{u}" y2="{v}" stroke="black" stroke-width="2" stroke-linecap="round"/>' for (x,y),(u,v) in lines)+'</svg>')
    print('Saved:',dest,'segments:',len(lines),'bounds:',w,h)


def report_stats(rows):
    for length in sorted(set(len(p) for n,p in rows)):
        group=[p for n,p in rows if len(p)==length]; print('Report length:',length,'count:',len(group))
        for i in range(min(length,64)):
            c=collections.Counter(p[i] for p in group); print(f'  byte {i}: {len(c)} unique; '+', '.join(f'{v:02x}={n}' for v,n in c.most_common(6)))

def usb_explore(path,cache):
    devices={}; streams=collections.defaultdict(list); requests={}; descriptors=[]
    try:
        for n,bus,dev,ep,tr,info,status,irp,p in usb_records(path):
            d=devices.setdefault((bus,dev),{'id':'unknown','interfaces':[],'count':0}); d['count']+=1
            if tr==2 and not info&1 and len(p)>=8 and p[1]==6: requests[irp]=(p[3],p[2])
            if tr==2 and info&1 and status==0 and p:
                req=requests.pop(irp,None)
                if req and req[0]==1 and len(p)>=18 and p[:2]==b'\x12\x01':
                    v,prod=struct.unpack_from('<HH',p,8); d['id']=f'{v:04x}:{prod:04x} (packet {n})'
                if req and req[0]==2 and p[:2]==b'\x09\x02':
                    i=0; interface=None
                    while i+2<=len(p) and 2<=p[i]<=len(p)-i:
                        q=p[i:i+p[i]]; i+=len(q)
                        if q[1]==4 and len(q)>=9:
                            interface={'number':q[2],'class':q[5],'subclass':q[6],'protocol':q[7],'endpoints':[]}; d['interfaces'].append(interface)
                        elif q[1]==5 and len(q)>=7 and interface is not None: interface['endpoints'].append(q[2])
                if req: descriptors.append((n,bus,dev,req[0],req[1],p.hex()))
            if tr==1 and p and ((ep&128 and info&1 and status==0) or (not ep&128 and not info&1)): streams[(bus,dev,ep)].append((n,p))
    except ValueError as e: print(e); return
    print('\nUSB DEVICE INVENTORY')
    for key,d in devices.items():
        print(key,d['id'],'packets:',d['count'])
        for i in d['interfaces']: print('  interface',i['number'],'class/subclass/protocol',i['class'],i['subclass'],i['protocol'],'endpoints',[hex(e) for e in i['endpoints']])
    with (cache/'usb_descriptors.tsv').open('w') as f:
        w=csv.writer(f,delimiter='\t');w.writerow(['packet','bus','device','type','index','data']);w.writerows(descriptors)
    keys=list(streams)
    for j,k in enumerate(keys,1): print(j,k,'reports:',len(streams[k]),'lengths:',dict(collections.Counter(len(p) for n,p in streams[k])))
    s=input('Interrupt stream number (Enter = back): ').strip()
    if not s.isdigit() or not 1<=int(s)<=len(keys):return
    k=keys[int(s)-1]; rows=streams[k]; prefix=cache/('usb_'+'_'.join(map(str,k)))
    with prefix.with_suffix('.tsv').open('w') as f:
        w=csv.writer(f,delimiter='\t');w.writerow(['packet','report']);w.writerows((n,p.hex()) for n,p in rows)
    print('Raw reports:',prefix.with_suffix('.tsv'))
    report_stats(rows)
    for n,bus,dev,typ,idx,raw in descriptors:
        if (bus,dev)==k[:2] and typ==0x22:
            print('HID report descriptor packet',n)
            try:
                for field in hid_layout(bytes.fromhex(raw)): print('  type/id/bit/size/count/page/usages/min/max/flags:',field)
            except ValueError as e: print(e)
    print('1 Keyboard (US boot layout)  2 Relative mouse (SVG)  3 Custom coordinates  4 Candidate mouse layouts  5 Output report transitions  Enter = back')
    s=input('Decoder: ').strip()
    if s=='5':
        prev=None
        for n,p in rows:
            if p!=prev: print(n,p.hex()); prev=p
        return
    if s=='4':
        for off in (0,1): mouse_svg(rows,cache/f'{prefix.name}_prefix{off}.svg',off,off+1,off+2)
        return
    if s=='3':
        try:
            button=int(input('Button byte: ')); xoff=int(input('X byte: ')); yoff=int(input('Y byte: ')); size=int(input('Coordinate bytes [1]: ') or 1); mask=int(input('Button mask [0x1]: ') or '0x1',0)
            absolute=input('Absolute coordinates? [y/N]: ').lower()=='y'; endian='big' if input('Big endian? [y/N]: ').lower()=='y' else 'little'
            if min(button,xoff,yoff)<0 or size not in (1,2,4) or not 1<=mask<=255: raise ValueError('Invalid layout')
        except ValueError as e: print(e); return
        mouse_svg(rows,cache/f'{prefix.name}_custom.svg',button,xoff,yoff,size,absolute,mask,endian); return
    if s not in ('1','2'):return
    default=1 if (s=='1' and all(len(p)==9 for n,p in rows)) or (s=='2' and all(len(p)==5 for n,p in rows) and len({p[0] for n,p in rows})==1 and len({p[1] for n,p in rows})>1) else 0
    try: offset=int(input(f'Report prefix bytes [{default}]: ').strip() or default)
    except ValueError:return
    if offset<0:return
    if s=='1':
        normal='1234567890'; shifted='!@#$%^&*()'; plain={40:'\n',43:'\t',44:' ',45:'-',46:'=',47:'[',48:']',49:'\\',51:';',52:"'",53:'`',54:',',55:'.',56:'/'}; upper=dict(zip(range(45,57),'_+{}|~:\"~<>?'))
        chars=[]; prev=set(); caps=False
        for n,p in rows:
            p=p[offset:]
            if len(p)<8:continue
            shift=bool(p[0]&0x22); keys_now=set(p[2:8])-{0}
            if keys_now&{1,2,3}:continue
            for code in dict.fromkeys(p[2:8]):
                if code not in keys_now-prev:continue
                if code==57:caps=not caps;continue
                if code==42:
                    if chars:chars.pop()
                    continue
                if 4<=code<=29: ch=chr(97+code-4);ch=ch.upper() if shift^caps else ch
                elif 30<=code<=39:ch=(shifted if shift else normal)[code-30]
                else:ch=upper.get(code,plain.get(code,'')) if shift else plain.get(code,'')
                chars.append(ch)
            prev=keys_now
        result=''.join(chars); dest=prefix.with_suffix('.txt');dest.write_text(result);print(result[:10000]);print('Saved:',dest)
    else:
        mouse_svg(rows,prefix.with_suffix('.svg'),offset,offset+1,offset+2)


def usb_data_explore(path, cache):
    """Export USB payload streams and reconstruct complete successful BOT commands."""
    root=cache/'usb_data_v7'; root.mkdir(exist_ok=True)
    streams={}; pending={}; active={}; commands=[]; issues=[]; handles={}
    def finish(c, ok, packet):
        data=bytes(c.pop('data')); c['actual']=len(data); c['end']=packet
        c['complete']=bool(ok and len(data)==c['length']); commands.append(c)
        if data:
            dest=root/f"bot_{c['bus']}_{c['dev']}_{c['packet']}.bin"; dest.write_bytes(data); c['file']=dest.name
    try:
        for n,bus,dev,ep,tr,info,status,irp,p in usb_records(path):
            if tr not in (2,3): continue
            key=(bus,dev,ep,tr); device=(bus,dev)
            if not info&1:
                pending[(device,irp)]=(n,key,p)
                continue
            req=pending.pop((device,irp),None)
            if status: continue
            if ep&128: payload=p; source=n
            elif req: source,_,payload=req
            else: continue
            if not payload: continue
            if key not in handles:
                stem='stream_'+'_'.join(map(str,key)); handles[key]=(open(root/(stem+'.bin'),'wb'),open(root/(stem+'.tsv'),'w')); handles[key][1].write('packet\tcompletion\toffset\tlength\n'); streams[key]=0
            raw,index=handles[key]; index.write(f'{source}\t{n}\t{streams[key]}\t{len(payload)}\n'); raw.write(payload); streams[key]+=len(payload)
            if tr!=3: continue
            if not ep&128 and len(payload)==31 and payload[:4]==b'USBC' and 1<=payload[14]<=16:
                if device in active: finish(active.pop(device),False,n)
                tag,length=struct.unpack_from('<II',payload,4); cdb=payload[15:15+payload[14]]
                active[device]=dict(bus=bus,dev=dev,packet=source,tag=tag,length=length,direction=bool(payload[12]&128),lun=payload[13]&15,cdb=cdb.hex(),opcode=cdb[0],data=bytearray(),file=''); continue
            c=active.get(device)
            if not c: continue
            if ep&128 and len(payload)==13 and payload[:4]==b'USBS':
                tag,residue=struct.unpack_from('<II',payload,4)
                if tag==c['tag']:
                    finish(active.pop(device),payload[12]==0 and residue==0,n); continue
            if bool(ep&128)==c['direction']:
                if len(c['data'])+len(payload)<=min(c['length'],64*1024*1024): c['data'].extend(payload)
                else: issues.append(f'Packet {n}: BOT length or safety limit exceeded'); finish(active.pop(device),False,n)
        for c in active.values(): finish(c,False,0)
    except ValueError as e: print(e); return
    finally:
        for pair in handles.values():
            for f in pair:f.close()
    print('\nUSB DATA STREAMS (bus, device, endpoint, transfer type)')
    for k,v in streams.items(): print(k,v,'bytes')
    fields=['bus','dev','lun','packet','end','tag','opcode','cdb','direction','length','actual','complete','file']
    with (root/'bot_commands.tsv').open('w') as f:
        w=csv.DictWriter(f,fieldnames=fields,delimiter='\t');w.writeheader();w.writerows(commands)
    print('BOT commands:',len(commands),'complete:',sum(c['complete'] for c in commands))
    sizes={}
    for c in commands:
        if c['complete'] and c['opcode']==0x25 and c['actual']>=8:
            sizes[(c['bus'],c['dev'],c['lun'])]=int.from_bytes((root/c['file']).read_bytes()[4:8],'big')
    groups=collections.defaultdict(list)
    for c in commands:
        if not c['complete'] or c['opcode'] not in (0x28,0x2a,0xa8,0xaa,0x88,0x8a):continue
        b=bytes.fromhex(c['cdb']); op=b[0]; width=16 if op in (0x88,0x8a) else 12 if op in (0xa8,0xaa) else 10
        if len(b)<width or c['direction']!=(op in (0x28,0xa8,0x88)):continue
        lba=int.from_bytes(b[2:10] if width==16 else b[2:6],'big'); count=int.from_bytes(b[10:14] if width==16 else b[6:10] if width==12 else b[7:9],'big')
        if count and c['actual']:groups[(c['bus'],c['dev'],c['lun'])].append((c,lba,count))
    for key,rows in groups.items():
        size=sizes.get(key)
        if not size:
            candidates={c['actual']//count for c,lba,count in rows if c['actual']%count==0}
            print('Device',key,'candidate block sizes:',sorted(candidates)); s=input('Block size (Enter = skip disk reconstruction): ').strip()
            if not s.isdigit():continue
            size=int(s)
        if not 1<=size<=65536:continue
        for direction in (True,False):
            stem='disk_'+'_'.join(map(str,key))+('_reads' if direction else '_writes'); selected=[(c,lba,count) for c,lba,count in rows if c['direction']==direction and c['actual']==count*size and (lba+count)*size<=16*1024**3]
            if not selected:continue
            with (root/(stem+'.img')).open('wb') as f,(root/(stem+'.tsv')).open('w') as idx:
                idx.write('packet\tlba\tblocks\tblock_size\n')
                for c,lba,count in selected:
                    f.seek(lba*size);f.write((root/c['file']).read_bytes());idx.write(f"{c['packet']}\t{lba}\t{count}\t{size}\n")
            print('Sparse image:',root/(stem+'.img'),'extents:',len(selected),'(later overlapping transfers win; holes are unknown)')
    with (root/'carved.tsv').open('w') as idx:
        idx.write('source\toffset\tlength\tfile\n')
        for src in sorted(root.glob('stream_*.bin')):
            if src.stat().st_size>128*1024**2: print('Carving skipped (size limit):',src.name);continue
            data=src.read_bytes()
            for sig,ext in [(b'\x89PNG\r\n\x1a\n','png'),(b'\xff\xd8\xff','jpg')]:
                for m in re.finditer(re.escape(sig),data):
                    start=m.start(); end=None
                    if ext=='jpg':
                        e=data.find(b'\xff\xd9',start+3); end=e+2 if e>=0 else None
                    else:
                        pos=start+8
                        while pos+12<=len(data):
                            length=int.from_bytes(data[pos:pos+4],'big'); typ=data[pos+4:pos+8]; nxt=pos+12+length
                            if nxt>len(data):break
                            if typ==b'IEND' and length==0:end=nxt;break
                            pos=nxt
                    if end and end-start<=32*1024**2:
                        name=f'{src.stem}_{start}.{ext}';(root/name).write_bytes(data[start:end]);idx.write(f'{src.name}\t{start}\t{end-start}\t{name}\n')
    for issue in issues:print(issue)
    print('Evidence directory:',root,'\nRaw bulk streams may contain serial data; inspect with strings or xxd. Control streams are raw, not decoded serial protocols.')

def dns_decode(label, encoding):
    """Strict, canonical decoding; preserve case for Base64."""
    try:
        b = label.encode('ascii')
        if encoding == 'hex':
            return bytes.fromhex(label) if re.fullmatch(r'(?:[0-9a-fA-F]{2})+', label) else None
        if encoding == 'base32':
            if not re.fullmatch(rb'[A-Z2-7]+=*', b.upper()): return None
            raw = base64.b32decode(b.upper().rstrip(b'=') + b'=' * (-len(b.rstrip(b'=')) % 8))
            return raw if base64.b32encode(raw).rstrip(b'=') == b.upper().rstrip(b'=') else None
        alt = b'-_' if encoding == 'base64url' else None
        alphabet = rb'[A-Za-z0-9_-]+=*' if alt else rb'[A-Za-z0-9+/]+=*'
        if not re.fullmatch(alphabet, b): return None
        raw = base64.b64decode(b.rstrip(b'=') + b'=' * (-len(b.rstrip(b'=')) % 4), altchars=alt, validate=True)
        return raw if base64.b64encode(raw, altchars=alt).rstrip(b'=') == b.rstrip(b'=') else None
    except (ValueError, UnicodeError):
        return None


def dns_reconstruct(rows, root, keyword=''):
    """Rows are (frame, label); keep every occurrence and export hypotheses."""
    root.mkdir(parents=True, exist_ok=True)
    flag_rx = re.compile(rb'(?:academy|picoCTF|HTB|flag|CTF)\{[A-Za-z0-9_@.!:+/=-]{1,256}\}', re.I)
    for encoding in ('base64', 'base64url', 'hex', 'base32'):
        decoded = [(n, label, dns_decode(label, encoding)) for n, label in rows]
        valid = [(n,l,b) for n,l,b in decoded if b]
        if not valid: continue
        stem = root / encoding
        raw = b''.join(b for n,l,b in valid)
        text = b''.join(b for n,l,b in valid if printable(b))
        clean = b''.join(b for n,l,b in valid if re.fullmatch(rb'[A-Za-z0-9_{}@.!:+/=-]+', b))
        with stem.with_suffix('.tsv').open('w') as f:
            w = csv.writer(f, delimiter='\t'); w.writerow(['frame','label','decoded_hex','printable','decoded_repr'])
            for n,l,b in decoded:
                w.writerow([n,l,b.hex() if b is not None else '',bool(b and printable(b)),repr(b)])
        print(f'\n{encoding}: {len(valid)}/{len(rows)} decoded fragments')
        for mode, data in [('raw',raw),('printable',text),('flagchars',clean)]:
            dest = root / f'{encoding}_{mode}.bin'; dest.write_bytes(data)
            hits = list(dict.fromkeys(m.group() for m in flag_rx.finditer(data)))
            if keyword:
                hits.extend(m.group() for m in re.finditer(rb'[ -~]{1,512}',data) if keyword.lower().encode() in m.group().lower())
            for hit in dict.fromkeys(hits): print(f'  [{mode} candidate] {hit.decode("ascii", "backslashreplace")}')
            (root / f'{encoding}_{mode}_strings.txt').write_text('\n'.join(m.group().decode('ascii') for m in re.finditer(rb'[ -~]{4,}',data))+'\n')
        print('  Printable reconstruction preview:',repr(text[:500]))
    print('Evidence and candidate reconstructions:',root)
    print('Filtered reconstructions are hypotheses; noise, repeated queries and missing packets can alter them.')


def dns_explore(path, cache, ask):
    groups = collections.defaultdict(list)
    with path.open(errors='replace') as f:
        for r in csv.DictReader(f, delimiter='\t'):
            src = r.get('ip.src') or r.get('ipv6.src') or 'unknown'
            for name in (r.get('dns.qry.name') or '').split(','):
                labels = name.rstrip('.').split('.')
                if len(labels) < 3: continue
                groups[(src, '.'.join(labels[1:]).lower())].append((r.get('frame.number'), labels[0]))
    ranked = []
    for key, rows in groups.items():
        unique = set(l for n,l in rows)
        encoded = sum(any(dns_decode(l,e) is not None for e in ('base64','base64url','hex','base32')) for l in unique)
        special = sum(bool(re.search(r'[+/=]',l)) for l in unique)
        score = encoded + 3*special
        ranked.append((score,key,rows,len(unique),encoded,special))
    ranked.sort(key=lambda x: (-x[0], x[1]))
    if not ranked: print('No DNS query subdomains found.'); return
    print('\nDNS EXFILTRATION CANDIDATES (heuristic ranking, not proof)')
    for i,(_, (src,domain),rows,unique,encoded,special) in enumerate(ranked[:50],1):
        print(f'{i:3} {src} | {domain} | queries={len(rows)} unique={unique} decodable={encoded} special={special}')
    s = ask('Domain number [1], or b to return: ') or '1'
    if not s.isdigit() or not 1 <= int(s) <= min(50,len(ranked)): return
    _,key,rows,*_ = ranked[int(s)-1]
    keyword = ask('Optional search keyword (Enter for standard flag patterns): ')
    root = cache / ('dns_exfil_'+hashlib.sha256(repr(key).encode()).hexdigest()[:12])
    root.mkdir(exist_ok=True)
    with (root/'queries.tsv').open('w') as f:
        w=csv.writer(f,delimiter='\t'); w.writerow(['frame','source','domain','label']); w.writerows((n,*key,l) for n,l in rows)
    dns_reconstruct(rows,root,keyword)
    seen=set(); unique_rows=[]
    for n,l in rows:
        if l not in seen: unique_rows.append((n,l)); seen.add(l)
    if len(unique_rows)!=len(rows):
        print('\nAlternative reconstruction: first occurrence of each label only')
        dns_reconstruct(unique_rows,root/'deduplicated',keyword)


def image_carve(data):
    """Bounded structural carving; candidates are not proof of valid images."""
    for m in re.finditer(rb'BM|\x89PNG\r\n\x1a\n|\xff\xd8\xff|GIF8[79]a|RIFF', data):
        s=m.start(); end=None; ext=None
        if m[0]==b'BM' and s+54<=len(data):
            size,=struct.unpack_from('<I',data,s+2); off,dib=struct.unpack_from('<II',data,s+10)
            if dib in (40,52,56,108,124) and 14+dib<=off<size and s+size<=len(data):
                w,h,planes,bpp=struct.unpack_from('<iiHH',data,s+18)
                if w>0 and h and planes==1 and bpp in (1,4,8,16,24,32): end=s+size; ext='bmp'
        elif m[0].startswith(b'\x89PNG'):
            pos=s+8
            while pos+12<=len(data):
                n,typ=struct.unpack_from('>I4s',data,pos); nxt=pos+12+n
                if nxt>len(data) or (pos==s+8 and (typ!=b'IHDR' or n!=13)): break
                if typ==b'IEND' and n==0: end=nxt; ext='png'; break
                pos=nxt
        elif m[0]==b'\xff\xd8\xff':
            e=data.find(b'\xff\xd9',s+3)
            if e>=0: end=e+2; ext='jpg'
        elif m[0]==b'RIFF' and data[s+8:s+12]==b'WEBP' and s+12<=len(data):
            end=s+8+struct.unpack_from('<I',data,s+4)[0]; ext='webp'
        if ext and end and s<end<=len(data): yield s,end,ext


def tftp_recover_images(path, dest):
    """Associate RRQ/WRQ with dynamic server TID, then reconstruct ordered DATA."""
    pending={}; active={}; sessions=[]
    with path.open(errors='replace') as f:
        for r in csv.DictReader(f,delimiter='\t'):
            try:
                raw=bytes.fromhex(r['udp.payload'].replace(':','')); n=int(r['frame.number'])
                src=(r.get('ip.src') or r.get('ipv6.src'),int(r['udp.srcport']))
                dst=(r.get('ip.dst') or r.get('ipv6.dst'),int(r['udp.dstport']))
            except (ValueError,KeyError,TypeError): continue
            if len(raw)<2: continue
            op=int.from_bytes(raw[:2],'big')
            if op in (1,2) and dst[1]==69:
                parts=raw[2:].split(b'\0')
                if len(parts)<3: continue
                key=(src,dst[0]); old=pending.get(key)
                if old and old['request']==raw: continue
                c=dict(frame=n,name=parts[0].decode('utf8','replace'),request=raw,op=op,client=src,server=dst[0],size=512,expected=1,data=bytearray(),last=None,done=False,issue='',duplicates=0)
                pending[key]=c; sessions.append(c); continue
            c=active.get((src,dst)) or active.get((dst,src))
            if not c:
                c=pending.get((dst,src[0]))
                if not c or op not in (3,4,5,6): continue
                pending.pop((dst,src[0]),None); active[(src,dst)]=c; c['tid']=src
            if op==6 and src==c.get('tid'):
                opts=raw[2:].rstrip(b'\0').split(b'\0')
                for k,v in zip(opts[::2],opts[1::2]):
                    if k.lower()==b'blksize' and v.isdigit() and 8<=int(v)<=65464: c['size']=int(v)
            if op==5: c['issue']='TFTP error'; continue
            if op!=3 or len(raw)<4 or src!=(c['tid'] if c['op']==1 else c['client']): continue
            if raw==c['last']: c['duplicates']+=1; continue
            if c['done'] or c['issue']: continue
            block=int.from_bytes(raw[2:4],'big'); payload=raw[4:]
            if block!=c['expected']: c['issue']=f'block gap: expected {c["expected"]}, got {block} at frame {n}'; continue
            if len(payload)>c['size'] or len(c['data'])+len(payload)>128*1024**2: c['issue']='block or size limit'; continue
            c['data'].extend(payload); c['last']=raw; c['expected']=(block+1)%65536; c['done']=len(payload)<c['size']
    for c in sessions:
        if not c['data']: continue
        name=re.sub(r'[^A-Za-z0-9._-]','_',c['name'].split('/')[-1])[:120] or 'unnamed'
        p=dest/f'{c["frame"]}_{name}'
        if not c['done'] or c['issue']: p=p.with_name(p.name+'.partial')
        p.write_bytes(c['data']); print('TFTP:',p.name,len(c['data']),'bytes',c['issue'] or ('final DATA seen' if c['done'] else 'incomplete'))
    return sessions


def image_explore(base,run,query,cache):
    root=Path(tempfile.mkdtemp(prefix='images_',dir=cache)); objects=root/'objects'; objects.mkdir(); images=root/'recovered'; images.mkdir()
    for proto in ('http','tftp','smb','imf'):
        dest=objects/proto; dest.mkdir()
        run(base+['-q','--export-objects',f'{proto},{dest}'],'image_export_'+proto,False)
    path=query('image_tftp_v1',['frame.number','ip.src','ipv6.src','ip.dst','ipv6.dst','udp.srcport','udp.dstport','udp.payload'],'tftp')
    if path:
        dest=objects/'tftp_manual'; dest.mkdir(); tftp_recover_images(path,dest)
    seen=set()
    with (root/'manifest.tsv').open('w') as f:
        writer=csv.writer(f,delimiter='\t'); writer.writerow(['source','offset','length','sha256','image'])
        def scan(data,source):
            for s,e,ext in image_carve(data):
                blob=data[s:e]; digest=hashlib.sha256(blob).hexdigest(); name=digest[:24]+'.'+ext
                if digest not in seen:
                    (images/name).write_bytes(blob); seen.add(digest); print('Image candidate:',name,len(blob),'bytes')
                writer.writerow([source,s,len(blob),digest,name])
        for p in objects.rglob('*'):
            if p.is_file() and not p.is_symlink() and p.stat().st_size<=128*1024**2: scan(p.read_bytes(),str(p.relative_to(root)))
        path=query('image_packet_payloads_v1',['frame.number','tcp.payload','udp.payload','data.data'],'tcp.payload || udp.payload || data.data')
        if path:
            with path.open(errors='replace') as src:
                for r in csv.DictReader(src,delimiter='\t'):
                    for k in ('tcp.payload','udp.payload','data.data'):
                        for value in (r.get(k) or '').split(','):
                            try: data=bytes.fromhex(value.replace(':',''))
                            except ValueError: continue
                            if data: scan(data,'frame '+r['frame.number']+' '+k)
    print('Unique image candidates:',len(seen),'Evidence:',root)

def data_explore(query, cache, ask):
    """Bounded offline payload and numeric-header candidate reconstruction."""
    import json, codecs, zlib
    cols = 'frame.number ip.src ipv6.src eth.src ip.dst ipv6.dst eth.dst tcp.stream udp.stream tcp.srcport tcp.dstport udp.srcport udp.dstport tcp.seq_raw ip.id ip.ttl frame.len udp.length tcp.payload udp.payload data.data'.split()
    path = query('data_discovery_v1', cols)
    if not path: return
    out = Path(tempfile.mkdtemp(prefix='data_analysis_', dir=cache))
    keyword = ask('Search keywords (comma separated; blank = flag patterns only): ')
    terms = [x.strip().lower() for x in keyword.split(',') if x.strip()]
    limit = 32 * 1024 * 1024
    groups = {}; headers = {}; skipped = 0; capped = 0
    def add(key, raw, frame):
        nonlocal capped
        if key not in groups:
            if len(groups) >= 10000: capped += 1; return
            groups[key] = [bytearray(), []]
        buf, frames = groups[key]
        if len(buf)+len(raw)>limit: capped += 1; return
        frames.append((frame,len(buf),len(raw))); buf.extend(raw)
    def first(r,k): return (r.get(k) or '').split(',')[0]
    with path.open(errors='replace') as f, (out/'packets.tsv').open('w') as evidence:
        w=csv.writer(evidence,delimiter='\t'); w.writerow(['frame','source','destination','protocol','sport','dport','payload_hex'])
        for r in csv.DictReader(f,delimiter='\t'):
            frame=first(r,'frame.number'); src=first(r,'ip.src') or first(r,'ipv6.src') or first(r,'eth.src'); dst=first(r,'ip.dst') or first(r,'ipv6.dst') or first(r,'eth.dst')
            proto='tcp' if first(r,'tcp.srcport') else 'udp' if first(r,'udp.srcport') else 'other'
            sp=first(r,proto+'.srcport'); dp=first(r,proto+'.dstport'); stream=first(r,proto+'.stream')
            field=next((k for k in (proto+'.payload','data.data') if r.get(k)),None)
            if field:
                for h in r[field].split(','):
                    try: raw=bytes.fromhex(h.replace(':',''))
                    except ValueError: skipped+=1; continue
                    if not raw: continue
                    w.writerow([frame,src,dst,proto,sp,dp,raw.hex()])
                    add(('flow',proto,src,dst,sp,dp,stream),raw,frame)
                    if proto=='udp':
                        add(('sender',proto,src,sp,dp),raw,frame)
                        add(('receiver',proto,dst,dp),raw,frame)
                        add(('service',proto,sp,dp),raw,frame)
            if proto in ('udp','tcp'):
                if field and any(h.replace(':','').lower() in ('7374617274','656e64') for h in r[field].split(',')): continue
                for field, key in [(proto+'.srcport',(proto,src,dst,dp)),(proto+'.dstport',(proto,src,dst,sp)),('ip.id',(proto,src,dst)),('ip.ttl',(proto,src,dst)),('frame.len',(proto,src,dst)),('udp.length',(proto,src,dst))]:
                    try: n=int(first(r,field),0)
                    except ValueError: continue
                    k=(field,)+key
                    if k not in headers and len(headers)>=10000: capped+=1; continue
                    seq=headers.setdefault(k,[])
                    if len(seq)<1000000: seq.append((frame,n))
                    else: capped+=1
    flag=re.compile(rb'[A-Za-z][A-Za-z0-9_]{1,30}\{[^\x00-\x20{}]{1,200}\}')
    manifest=(out/'manifest.jsonl').open('w'); hits=(out/'matches.txt').open('w'); readable=(out/'readable.txt').open('w')
    count=0; matches=0
    def save(key,raw,frames,method):
        nonlocal count,matches
        count+=1; name=f'{count:06d}_{method}.bin'; (out/name).write_bytes(raw)
        manifest.write(json.dumps(dict(file=name,group=key,method=method,size=len(raw),sha256=hashlib.sha256(raw).hexdigest(),first_frame=frames[0][0] if frames else None))+'\n')
        with (out/(name+'.frames.tsv')).open('w') as f:
            csv.writer(f,delimiter='\t').writerows(frames)
        candidates=[]
        for m in re.finditer(rb'[\x20-\x7e]{4,}',raw):
            s=m.group().decode('ascii'); readable.write(f'{name} offset={m.start()} {s}\n')
        for m in flag.finditer(raw): candidates.append((m.start(),m.group().decode('ascii','replace')))
        low=raw.lower()
        for term in terms:
            needle=term.encode('utf-8'); pos=0
            while True:
                pos=low.find(needle,pos)
                if pos<0: break
                candidates.append((pos,repr(raw[max(0,pos-40):pos+len(needle)+80]))); pos+=len(needle)
        for offset,s in dict.fromkeys(candidates):
            matches+=1; line=f'{name} offset={offset} {s} | {key}'
            hits.write(line+'\n')
            if matches<=100: print('[match]',line[:500])
    def variants(raw):
        seen={hashlib.sha256(raw).digest()}; queue=[(raw,'raw',0)]; emitted=0
        while queue and emitted<64:
            b,method,depth=queue.pop(0)
            if depth>=2 or len(b)>limit: continue
            opts=[]
            if b'\0' in b:
                for enc in ('utf-16le','utf-16be'):
                    for shift in (0,1):
                        try:
                            t=b[shift:len(b)-(len(b)-shift)%2].decode(enc).strip('\0')
                            if t and sum(c.isprintable() and ord(c)<128 for c in t)/len(t)>.8: opts.append((t.encode(),enc+str(shift)))
                        except UnicodeError: pass
            if b and sum(32<=x<=126 or x in (9,10,13) for x in b)/len(b)>.85:
                opts.extend([(b[::-1],'reverse'),(codecs.decode(b.decode('ascii','replace'),'rot_13').encode(),'rot13')])
                compact=re.sub(rb'\s+',b'',b)
                tokens=[compact]+[m.group() for m in re.finditer(rb'[A-Za-z0-9+/_=-]{12,}',b)][:32]
                for t in tokens:
                    if len(t)>=8 and len(t)%2==0 and re.fullmatch(rb'[0-9a-fA-F]+',t): opts.append((bytes.fromhex(t.decode()),'hex'))
                    if len(t)>=8 and re.fullmatch(rb'[A-Za-z0-9+/_-]+={0,2}',t):
                        try: opts.append((base64.b64decode(t+b'='*(-len(t)%4),altchars=b'-_',validate=True),'base64'))
                        except ValueError: pass
                if re.search(rb'%[0-9a-fA-F]{2}',b): opts.append((urllib.parse.unquote_to_bytes(b),'url'))
            if b.startswith(b'\x1f\x8b') or b[:1]==b'x':
                try:
                    d=zlib.decompressobj(47); v=d.decompress(b,limit+1)
                    if d.eof and len(v)<=limit: opts.append((v,'inflate'))
                except zlib.error: pass
            for v,m in opts:
                h=hashlib.sha256(v).digest()
                if not v or len(v)>limit or h in seen: continue
                seen.add(h); emitted+=1; tag=method+'_'+m; yield v,tag
                queue.append((v,tag,depth+1))
                if emitted>=64: break
    try:
        for key,(buf,frames) in groups.items():
            raw=bytes(buf); save(key,raw,frames,'raw')
            for v,m in variants(raw): save(key,v,frames,m)
        for key,seq in headers.items():
            if len(seq)<5: continue
            vals=[n for _,n in seq]; unique=set(vals)
            if len(unique)<4 or max(vals)-min(vals)>94: continue
            offsets=set(range(max(0,max(vals)-126),min(vals)-32+1))
            for offset in sorted(offsets):
                raw=bytes(n-offset for n in vals)
                if offset%1000 and not flag.search(raw) and not any(t.encode() in raw.lower() for t in terms): continue
                save(key,raw,[(f,i,1) for i,(f,n) in enumerate(seq)],'offset_'+str(offset))
    finally:
        manifest.close(); hits.close(); readable.close()
    print(f'[+] {count} artifacts, {matches} matches; skipped malformed={skipped}, limit skips={capped}')
    print('[+] Evidence:',out)
    print('[!] TCP payloads are capture-order candidates, not sequence-aware reassembly. Decoded frame maps refer to parent raw data.')


def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('-f','--file',required=True,type=Path); p.add_argument('-o','--output',type=Path)
    p.add_argument('--sample',type=int,default=10000,help='Initial packet sample; 0 scans entire capture')
    p.add_argument('--page-size',type=int,default=25)
    a=p.parse_args()
    if not a.file.is_file(): p.error('Need a readable capture')
    if a.sample<0 or a.page_size<1: p.error('Invalid sample/page size')
    os.umask(0o077)
    root=(a.output or Path(a.file.stem+'_explorer')).resolve(); root.mkdir(parents=True,exist_ok=True)
    base=['tshark','-n','-r',str(a.file.resolve())]
    stat=a.file.stat(); identity=repr((str(a.file.resolve()),stat.st_size,stat.st_mtime_ns))
    cache=root/('cache_'+hashlib.sha256(identity.encode()).hexdigest()[:16]); cache.mkdir(exist_ok=True)
    if not shutil.which('tshark'):
        print('TShark unavailable; USB-only mode')
        usb_explore(a.file,cache); return
    log=root/'errors.log'
    def run(cmd, label, reuse=True):
        key=hashlib.sha256(repr(cmd).encode()).hexdigest()[:16]; dest=cache/(label+'_'+key+'.txt')
        if reuse and dest.exists(): print('[cached]',label); return dest
        print('[working]',label,'(Ctrl+C to exit)',flush=True)
        tmp=dest.with_suffix('.partial')
        try:
            with tmp.open('wb') as out, log.open('ab') as err:
                proc=subprocess.Popen(cmd,stdout=out,stderr=err)
                try: rc=proc.wait()
                except KeyboardInterrupt:
                    proc.terminate()
                    try: proc.wait(timeout=3)
                    except subprocess.TimeoutExpired: proc.kill(); proc.wait()
                    raise
            if rc: print('Command failed; see',log); return None
            tmp.replace(dest); return dest
        finally: tmp.unlink(missing_ok=True)
    def ask(prompt): return input(prompt).strip()
    def view(path):
        if not path:return
        print('Saved:',path)
        with path.open(errors='replace') as f:
            while True:
                n=0
                for _ in range(a.page_size):
                    line=f.readline()
                    if not line: break
                    print(line.rstrip()[:2000]); n+=1
                if n<a.page_size:break
                if ask('[Enter] next page | [b] menu: ').lower()=='b':break
    def query(label, cols, filt='', extra=()):
        cols=list(dict.fromkeys(c for c in cols if c in fields))
        if not cols: print('No supported fields'); return None
        args=list(extra)+(['-Y',filt] if filt else [])+['-T','fields','-E','header=y','-E','occurrence=a']
        for c in cols:args+=['-e',c]
        return run(base+args,label)
    registry=run(['tshark','-G','fields'],'fields'); preg=run(['tshark','-G','protocols'],'protocols')
    if not registry or not preg:return
    fields={}; protocols={}
    for line in registry.open(errors='replace'):
        s=line.rstrip('\n').split('\t')
        if len(s)>4 and s[0]=='F':fields[s[2]]=(s[1],s[4])
    for line in preg.open(errors='replace'):
        s=line.rstrip('\n').split('\t')
        if len(s)>=3:protocols[s[-1]]=s[0]
    common='frame.number frame.time_relative ip.src ipv6.src ip.dst ipv6.dst'.split()
    indexcols=common+'frame.len frame.protocols _ws.col.Protocol _ws.col.Info tcp.stream udp.stream eth.src eth.dst eth.type'.split()
    counts=collections.Counter(); index=None
    def inventory(limit):
        nonlocal index,counts
        index=query('packet_index',indexcols,extra=['-c',str(limit)] if limit else [])
        counts=collections.Counter()
        if index:
            with index.open(errors='replace') as f:
                for row in csv.DictReader(f,delimiter='\t'):counts.update(set((row.get('frame.protocols') or '').split(':'))-{''})
        print('Protocol inventory:', 'first '+str(limit)+' packets (sample)' if limit else 'entire capture')
        for k,v in counts.most_common():print(f'{v:10,d}  {k:20} {protocols.get(k,"")}')
    def choose_protocol():
        choices=[k for k,_ in counts.most_common() if k in protocols]
        for i,k in enumerate(choices,1):print(f'{i:3} {k} ({counts[k]})')
        s=ask('Protocol number or abbreviation: ')
        if s.isdigit() and 1<=int(s)<=len(choices):return choices[int(s)-1]
        return s if s in protocols else None
    inventory(a.sample)
    while True:
        print('\nPCAP FORENSIC EXPLORER |',a.file.name,'|',stat.st_size,'bytes')
        print('1 Capture info   2 Protocol inventory (full)   3 Endpoints\n4 Conversations  5 Explore protocol fields     6 Browse packets\n7 Search bytes   8 Follow stream               9 Export objects\n10 Strings       11 Ethernet ASCII             12 Indicators\n13 BitTorrent    14 Export cached result\n15 Automatic artifact discovery   16 USB forensic explorer   17 USB data reconstruction\n18 DNS exfiltration detection and reconstruction\n19 Image detection and extraction\n20 Automatic data extraction and decoding   Ctrl+C Exit')
        opt=ask('Select: ')
        if opt=='1':
            print(a.file.resolve(),stat.st_size,'bytes');
            if shutil.which('capinfos'):view(run(['capinfos',str(a.file.resolve())],'capture_info'))
        elif opt=='2':inventory(0)
        elif opt in ('3','4'):
            kind=ask('eth/ip/ipv6/tcp/udp [ip]: ') or 'ip'
            if kind in ('eth','ip','ipv6','tcp','udp'):view(run(base+['-q','-z',('endpoints' if opt=='3' else 'conv')+','+kind],'network'))
        elif opt=='5':
            proto=choose_protocol()
            if not proto:continue
            matches=[k for k,(desc,parent) in fields.items() if parent==proto or k.startswith(proto+'.')]
            term=ask('Field search (blank = all): ').lower(); matches=[k for k in matches if term in (k+' '+fields[k][0]).lower()]
            for i,k in enumerate(matches,1):print(f'{i:4} {k} | {fields[k][0]}')
            sel=ask('Field numbers separated by spaces, or Enter for suggested fields: ')
            cols=[matches[int(x)-1] for x in sel.split() if x.isdigit() and 1<=int(x)<=len(matches)] if sel else PROFILES.get(proto,'').split()
            if not cols:cols=matches[:10]
            view(query('protocol_'+re.sub(r'[^\w-]','_',proto),common+cols,proto))
        elif opt=='6':
            s=ask('Packet number for full detail, display filter, or Enter for cached index: ')
            if not s:view(index)
            elif s.isdigit():view(run(base+['-c',s,'-Y','frame.number == '+s,'-V','-x'],'packet'))
            else:view(query('filtered_packets',indexcols,s))
        elif opt=='7':
            s=ask('Literal text to find: ')
            if s:view(query('search',indexcols,'frame contains '+':'.join(f'{b:02x}' for b in s.encode())))
        elif opt=='8':
            t=ask('tcp or udp: '); s=ask('Stream number: ')
            if t in ('tcp','udp') and s.isdigit():view(run(base+['-q','-z',f'follow,{t},ascii,{s}'],'stream'))
        elif opt=='9':
            print('Supported exporters:'); subprocess.run(['tshark','--export-objects','help'])
            t=ask('Exporter name: ')
            if re.fullmatch(r'[a-zA-Z0-9_-]+',t):
                dest=Path(tempfile.mkdtemp(prefix=t+'_',dir=root)); result=run(base+['-q','--export-objects',f'{t},{dest}'],'objects',False)
                if result: print('Objects:',dest)
                else: print('Export failed; output may be incomplete:',dest)
        elif opt in ('10','12'):
            if not shutil.which('strings'):print('Install binutils');continue
            path=run(['strings','-a','-n','6',str(a.file.resolve())],'strings')
            if not path:continue
            pattern=ask('Regex filter (blank for all): ') if opt=='10' else r'https?://[^\s]+|[\w.+-]+@[\w.-]+\.[a-zA-Z]{2,}|(?:academy|picoCTF|HTB|flag)\{[^}]+\}'
            if not pattern:pattern='.*'
            try:rx=re.compile(pattern,re.I)
            except re.error as e:print(e);continue
            dest=cache/('strings_filter_'+hashlib.sha256(pattern.encode()).hexdigest()[:16]+'.txt')
            with path.open(errors='replace') as src,dest.open('w') as out:
                hits=collections.Counter(line.rstrip('\n') for line in src if rx.search(line))
                for line,count in hits.most_common():out.write(f'{count:8} | {line}\n')
            view(dest)
        elif opt=='13':
            if 'udp.payload' not in fields and 'bittorrent.info_hash' not in fields:
                print('No supported payload or BitTorrent hash fields');continue
            filters=[]
            if 'udp.payload' in fields:filters.append('udp contains 39:3a:69:6e:66:6f:5f:68:61:73:68:32:30:3a')
            if 'bittorrent.info_hash' in fields:filters.append('bittorrent.info_hash')
            path=query('torrent_v3',common+['udp.srcport','udp.dstport','bittorrent.info_hash','udp.payload'],' || '.join(filters))
            if not path:continue
            summary=path.with_suffix('.summary.txt'); detail=path.with_suffix('.evidence.tsv')
            if not (summary.exists() and detail.exists()):
                counts_h=collections.Counter(); names_h=collections.defaultdict(set); types_h=collections.defaultdict(collections.Counter)
                tmp=detail.with_suffix('.partial'); stmp=summary.with_suffix('.partial')
                try:
                    with path.open(errors='replace') as f,tmp.open('w') as out:
                        writer=csv.writer(out,delimiter='\t'); writer.writerow(['hash','packet','source','destination','source_port','destination_port','query','candidate_name'])
                        for r in csv.DictReader(f,delimiter='\t'):
                            try:raw=bytes.fromhex((r.get('udp.payload') or '').split(',')[0].replace(':',''))
                            except ValueError:raw=b''
                            hs,ns,qs=torrent_artifacts(raw)
                            for h in (r.get('bittorrent.info_hash') or '').split(','):
                                h=h.replace(':','').lower()
                                if re.fullmatch(r'[0-9a-f]{40}',h):hs.add(h)
                            for h in sorted(hs):
                                counts_h[h]+=1
                                linked=ns if len(hs)==1 else set()
                                names_h[h].update(linked); types_h[h].update(qs)
                                writer.writerow([h,r.get('frame.number'),r.get('ip.src') or r.get('ipv6.src'),r.get('ip.dst') or r.get('ipv6.dst'),r.get('udp.srcport'),r.get('udp.dstport'),','.join(sorted(qs)),repr(sorted(linked))])
                    with stmp.open('w') as out:
                        print(f'Unique info hashes: {len(counts_h)} (packet counts, not download counts)',file=out)
                        for i,(h,n) in enumerate(counts_h.most_common(),1):
                            print(f'{i:3} {n:8} | {h} | names={sorted(names_h[h])!r} | queries={dict(types_h[h])}',file=out)
                    tmp.replace(detail);stmp.replace(summary)
                finally:tmp.unlink(missing_ok=True);stmp.unlink(missing_ok=True)
            view(summary)
            print('Packet-level evidence:',detail)
            h=ask('Hash to browse packet evidence (Enter for menu): ').lower()
            if re.fullmatch(r'[0-9a-f]{40}',h):
                dest=cache/('torrent_hash_'+h+'.txt')
                with detail.open() as f,dest.open('w') as out:
                    out.write(next(f,''))
                    for line in f:
                        if line.startswith(h+'\t'):out.write(line)
                view(dest)
        elif opt=='11':
            if opt=='11':
                path=query('ethernet',['frame.number','eth.dst','eth.src','eth.type','data.data'],'eth && data')
            if not path:continue
            dest=path.with_suffix('.decoded.txt')
            with path.open(errors='replace') as f,dest.open('w') as out:
                for r in csv.DictReader(f,delimiter='\t'):
                    try:
                        if opt=='11':
                            raw=bytes.fromhex(''.join((r.get(k) or '').split(',')[0].replace(':','').replace('0x','') for k in ('eth.dst','eth.src','eth.type','data.data')))
                            if raw and all(32<=b<127 for b in raw):
                                msg=raw.decode(); print(r['frame.number'],msg,file=out)
                                try:
                                    decoded=base64.b64decode(msg[14:],validate=True)
                                    if decoded and all(32<=b<127 for b in decoded):print('  Base64:',decoded.decode(),file=out)
                                except ValueError:pass
                    except (ValueError,KeyError):continue
            view(dest)
        elif opt=='15':
            db=cache/'artifacts_v4.sqlite'; tmp=cache/'artifacts_v4.partial'
            if not db.exists():
                cols=common+['tcp.payload','udp.payload','data.data','eth.dst','eth.src','eth.type']
                path=query('artifact_payloads_v4',cols)
                if not path:continue
                tmp.unlink(missing_ok=True)
                conn=sqlite3.connect(tmp)
                try:
                    conn.execute('CREATE TABLE evidence (kind TEXT, packet INTEGER, source TEXT, destination TEXT, layer TEXT, offset INTEGER, value TEXT, decoded TEXT)')
                    with path.open(errors='replace') as f:
                        for i,r in enumerate(csv.DictReader(f,delimiter='\t'),1):
                            src=r.get('ip.src') or r.get('ipv6.src') or r.get('eth.src'); dst=r.get('ip.dst') or r.get('ipv6.dst') or r.get('eth.dst')
                            layer=next((k for k in ('tcp.payload','udp.payload','data.data') if r.get(k)),None)
                            if not layer:continue
                            for payload in r[layer].split(','):
                                try:raw=bytes.fromhex(payload.replace(':',''))
                                except ValueError:continue
                                rows=[(k,int(r['frame.number']),src,dst,layer,o,v,d) for k,o,v,d in discover(raw)]
                                if layer=='data.data' and r.get('eth.type'):
                                    try: header=bytes.fromhex(''.join((r.get(k) or '').split(',')[0].replace(':','').replace('0x','') for k in ('eth.dst','eth.src','eth.type')))
                                    except ValueError:header=b''
                                    if len(header)==14 and printable(header):
                                        if printable(header+raw):rows.append(('Ethernet ASCII',int(r['frame.number']),src,dst,'ethernet reconstructed',0,(header+raw).decode(),''))
                                conn.executemany('INSERT INTO evidence VALUES (?,?,?,?,?,?,?,?)',rows)
                            if i%10000==0: print(f'[working] {i:,} packets indexed',flush=True)
                    conn.execute('CREATE INDEX evidence_kind_value ON evidence(kind,value)');conn.commit();conn.close();tmp.replace(db)
                finally:
                    conn.close();tmp.unlink(missing_ok=True)
            with sqlite3.connect(db) as conn:
                while True:
                    categories=conn.execute('SELECT kind,COUNT(*),COUNT(DISTINCT value) FROM evidence GROUP BY kind ORDER BY kind').fetchall()
                    print('\nArtifact candidates (occurrences / unique values)')
                    for i,(k,n,u) in enumerate(categories,1):print(f'{i:3} {k:25} {n:9,} / {u:,}')
                    sel=ask('Category number, or Enter for main menu: ')
                    if not sel:break
                    if not sel.isdigit() or not 1<=int(sel)<=len(categories):continue
                    kind=categories[int(sel)-1][0]; term=ask('Search value or decoded text (blank = all): ')
                    params=(kind,term,term); where='kind=? AND (instr(lower(value),lower(?))>0 OR instr(lower(decoded),lower(?))>0)'
                    key=hashlib.sha256(repr(params).encode()).hexdigest()[:16]
                    for mode,sql,headers in [('summary','SELECT COUNT(*),MIN(packet),value,decoded FROM evidence WHERE '+where+' GROUP BY value,decoded ORDER BY COUNT(*) DESC',['count','first_packet','value','decoded']),('evidence','SELECT packet,source,destination,layer,offset,value,decoded FROM evidence WHERE '+where+' ORDER BY packet',['packet','source','destination','layer','offset','value','decoded'])]:
                        dest=cache/f'artifact_{mode}_{key}.tsv'
                        with dest.open('w') as out:
                            w=csv.writer(out,delimiter='\t');w.writerow(headers);w.writerows(conn.execute(sql,params))
                        if mode=='summary':view(dest)
                        else:print('Packet evidence:',dest)
                    if ask('Browse packet evidence? [y/N]: ').lower()=='y':view(dest)
        elif opt=='16':usb_explore(a.file,cache)
        elif opt=='17':usb_data_explore(a.file,cache)
        elif opt=='18':
            path=query('dns_exfil_queries_v1',common+['dns.qry.name'],'dns.flags.response == 0 && dns.qry.name')
            if path:
                try: dns_explore(path,cache,ask)
                except (csv.Error,OSError) as e: print('DNS analysis failed:',e)
        elif opt=='19':
            try: image_explore(base,run,query,cache)
            except (OSError,csv.Error,ValueError) as e: print('Image analysis failed:',e)
        elif opt=='20':
            try: data_explore(query,cache,ask)
            except (OSError,csv.Error,ValueError) as e: print('Data analysis failed:',e)
        elif opt=='14':
            paths=sorted(list(cache.glob('*.txt'))+list(cache.glob('*.tsv')))
            for i,path in enumerate(paths,1):print(i,path.name)
            s=ask('Result number: ')
            if s.isdigit() and 1<=int(s)<=len(paths):
                dest=root/('export_'+paths[int(s)-1].name); shutil.copyfile(paths[int(s)-1],dest); print(dest)
        else:print('Choose a menu option.')

if __name__=='__main__':
    try:main()
    except csv.Error as e: print("CSV parsing failed:",e); sys.exit(1)
    except (KeyboardInterrupt,EOFError):print('\nExiting PCAP explorer. Completed cached results retained.');sys.exit(130)
