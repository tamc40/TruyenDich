"""Tokenizer for Argos packages that ship Moses/BPE rather than SentencePiece."""
class BPETokenizer:
    def __init__(self, path, source, target):
        from sacremoses import MosesTokenizer, MosesDetokenizer, MosesPunctNormalizer
        from subword_nmt.apply_bpe import BPE
        self.tokenizer=MosesTokenizer(lang=source)
        self.detokenizer=MosesDetokenizer(lang=target)
        self.normalizer=MosesPunctNormalizer(lang=source)
        with path.open(encoding='utf-8') as codes:self.bpe=BPE(codes)

    def encode(self, text, out_type=str):
        tokens=self.tokenizer.tokenize(self.normalizer.normalize(text))
        return self.bpe.segment_tokens(tokens)

    def decode(self, tokens):
        return self.detokenizer.detokenize(' '.join(tokens).replace('@@ ','').split())
