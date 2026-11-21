"""Glossary lookup: the reviewed seed, its embeddings and the search over it.

The embedding model and its vector size are fixed by the decision record on local multilingual
embeddings: the `glossary_entry` table's vector column has this dimension, so changing the model
means a migration and re-embedding every entry through the import.
"""

from typing import Final

EMBEDDING_MODEL: Final = "intfloat/multilingual-e5-small"
EMBEDDING_REVISION: Final = "614241f622f53c4eeff9890bdc4f31cfecc418b3"  # Hugging Face commit
EMBEDDING_DIM: Final = 384
# e5 models are trained with these prefixes; leaving them out costs recall.
EMBEDDING_QUERY_PREFIX: Final = "query: "
EMBEDDING_PASSAGE_PREFIX: Final = "passage: "
