package vn.edu.hust.search.lucene;

import org.apache.lucene.index.LeafReader;
import org.apache.lucene.index.LeafReaderContext;
import org.apache.lucene.index.PostingsEnum;
import org.apache.lucene.index.Term;
import org.apache.lucene.search.DocIdSetIterator;
import org.apache.lucene.search.Explanation;
import org.apache.lucene.search.FilterScorer;
import org.apache.lucene.search.IndexSearcher;
import org.apache.lucene.search.Query;
import org.apache.lucene.search.QueryVisitor;
import org.apache.lucene.search.ScoreMode;
import org.apache.lucene.search.Scorer;
import org.apache.lucene.search.ScorerSupplier;
import org.apache.lucene.search.Weight;

import java.io.IOException;
import java.util.Objects;

/**
 * Zero-dependency Lucene 10 query wrapper that applies a multiplicative penalty
 * (0 &lt; hubFactor &lt;= 1.0) to documents matching a hub marker term (e.g. is_hub=true).
 * Because scores are only scaled downward, inner max-score bounds remain sound for Block-Max WAND.
 */
public final class HubPenaltyQuery extends Query {

    private final Query inner;
    private final Term hubTerm;
    private final float hubFactor;

    public HubPenaltyQuery(Query inner, String hubField, String hubValue, float hubFactor) {
        if (inner == null) {
            throw new IllegalArgumentException("inner query must not be null");
        }
        if (hubFactor <= 0.0f || hubFactor > 1.0f) {
            throw new IllegalArgumentException("hubFactor must be in (0.0, 1.0], got " + hubFactor);
        }
        this.inner = inner;
        this.hubTerm = new Term(hubField, hubValue);
        this.hubFactor = hubFactor;
    }

    public Query getInner() {
        return inner;
    }

    public float getHubFactor() {
        return hubFactor;
    }

    @Override
    public Query rewrite(IndexSearcher indexSearcher) throws IOException {
        if (hubFactor >= 1.0f) {
            return inner.rewrite(indexSearcher);
        }
        Query rewritten = inner.rewrite(indexSearcher);
        if (rewritten != inner) {
            return new HubPenaltyQuery(rewritten, hubTerm.field(), hubTerm.text(), hubFactor);
        }
        return super.rewrite(indexSearcher);
    }

    @Override
    public void visit(QueryVisitor visitor) {
        inner.visit(visitor);
    }

    @Override
    public Weight createWeight(IndexSearcher searcher, ScoreMode scoreMode, float boost) throws IOException {
        Weight innerWeight = searcher.createWeight(inner, scoreMode, boost);
        if (!scoreMode.needsScores()) {
            return innerWeight;
        }
        return new Weight(this) {
            @Override
            public Explanation explain(LeafReaderContext context, int doc) throws IOException {
                Explanation innerExp = innerWeight.explain(context, doc);
                if (!innerExp.isMatch()) {
                    return innerExp;
                }
                if (isHubDoc(context.reader(), doc)) {
                    return Explanation.match(
                            innerExp.getValue().floatValue() * hubFactor,
                            "multiplicative hub penalty (" + hubTerm.field() + "=" + hubTerm.text() + ")",
                            innerExp,
                            Explanation.match(hubFactor, "hubFactor")
                    );
                }
                return innerExp;
            }

            @Override
            public ScorerSupplier scorerSupplier(LeafReaderContext context) throws IOException {
                ScorerSupplier innerSupplier = innerWeight.scorerSupplier(context);
                if (innerSupplier == null) {
                    return null;
                }
                return new ScorerSupplier() {
                    @Override
                    public Scorer get(long leadCost) throws IOException {
                        Scorer innerScorer = innerSupplier.get(leadCost);
                        if (innerScorer == null) {
                            return null;
                        }
                        PostingsEnum hubPostings = context.reader().postings(hubTerm, PostingsEnum.NONE);
                        if (hubPostings == null) {
                            return innerScorer;
                        }
                        return new HubPenaltyScorer(innerScorer, hubPostings, hubFactor);
                    }

                    @Override
                    public long cost() {
                        return innerSupplier.cost();
                    }
                };
            }

            @Override
            public boolean isCacheable(LeafReaderContext ctx) {
                return innerWeight.isCacheable(ctx);
            }
        };
    }

    private boolean isHubDoc(LeafReader reader, int doc) throws IOException {
        PostingsEnum postings = reader.postings(hubTerm, PostingsEnum.NONE);
        if (postings == null) {
            return false;
        }
        return postings.advance(doc) == doc;
    }

    private static final class HubPenaltyScorer extends FilterScorer {
        private final DocIdSetIterator hubIter;
        private final float factor;
        private int lastHubDoc = -1;

        HubPenaltyScorer(Scorer in, DocIdSetIterator hubIter, float factor) {
            super(in);
            this.hubIter = hubIter;
            this.factor = factor;
        }

        @Override
        public float score() throws IOException {
            float base = in.score();
            int doc = in.docID();
            if (lastHubDoc < doc) {
                lastHubDoc = hubIter.advance(doc);
            }
            return lastHubDoc == doc ? base * factor : base;
        }

        @Override
        public float getMaxScore(int upTo) throws IOException {
            return in.getMaxScore(upTo);
        }
    }

    @Override
    public String toString(String field) {
        return "HubPenalty(" + inner.toString(field) + ", " + hubTerm.field() + "=" + hubTerm.text() + " * " + hubFactor + ")";
    }

    @Override
    public boolean equals(Object o) {
        if (this == o) return true;
        if (!(o instanceof HubPenaltyQuery that)) return false;
        return Float.compare(that.hubFactor, hubFactor) == 0
                && inner.equals(that.inner)
                && hubTerm.equals(that.hubTerm);
    }

    @Override
    public int hashCode() {
        return Objects.hash(classHash(), inner, hubTerm, hubFactor);
    }
}
