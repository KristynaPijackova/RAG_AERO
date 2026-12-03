FROM python:3.12-slim

WORKDIR /srv
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
# Slovník tokenizéru stáhnout už při buildu (build má internet, Container App za firewallem nemusí).
# Když se nepovede, aplikace počítá tokeny odhadem (app/tokens.py).
ENV TIKTOKEN_CACHE_DIR=/srv/.tiktoken
RUN python -c "import tiktoken; tiktoken.get_encoding('cl100k_base')" || echo "tiktoken: slovník nestažen, použije se odhad"
COPY app ./app
COPY static ./static
# PDF.js pro náhled dokumentů v aplikaci – stáhne se při buildu, prohlížeč ho pak bere ze stejného serveru.
# Když se stažení nepovede, build pokračuje a stránka si PDF.js načte z cdnjs (static/index.html).
RUN python -c "import pathlib, urllib.request as u; d = pathlib.Path('static/vendor/pdfjs'); d.mkdir(parents=True, exist_ok=True); [u.urlretrieve('https://cdnjs.cloudflare.com/ajax/libs/pdf.js/3.11.174/' + f, d / f) for f in ('pdf.min.js', 'pdf.worker.min.js')]"     || echo "PDF.js: stažení se nepovedlo, použije se CDN"
COPY scripts ./scripts
COPY eval ./eval

ENV PYTHONUNBUFFERED=1
EXPOSE 80
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "80", "--proxy-headers", "--forwarded-allow-ips", "*"]
