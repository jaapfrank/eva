package nl.jaapfrank.eva.display;

import org.junit.Test;
import static org.junit.Assert.assertEquals;

public class RendererRecoveryBudgetTest {
    @Test public void burstIsBoundedEvenAfterFurtherFailures() {
        RendererRecoveryBudget budget = new RendererRecoveryBudget();
        assertEquals(1_000L, budget.nextDelayMs(0));
        assertEquals(4_000L, budget.nextDelayMs(4_000));
        assertEquals(-1L, budget.nextDelayMs(20_000));
        assertEquals(-1L, budget.nextDelayMs(139_999));
    }

    @Test public void quietPeriodRestoresAutomaticRecovery() {
        RendererRecoveryBudget budget = new RendererRecoveryBudget();
        budget.nextDelayMs(0);
        budget.nextDelayMs(1_000);
        assertEquals(-1L, budget.nextDelayMs(2_000));
        assertEquals(1_000L, budget.nextDelayMs(122_000));
    }
}
