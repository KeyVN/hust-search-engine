package vn.edu.hust.search.controller;

import com.sun.net.httpserver.HttpServer;
import org.junit.jupiter.api.AfterAll;
import org.junit.jupiter.api.BeforeEach;
import org.junit.jupiter.api.Test;
import org.springframework.beans.factory.annotation.Autowired;
import org.springframework.boot.test.autoconfigure.web.servlet.AutoConfigureMockMvc;
import org.springframework.boot.test.context.SpringBootTest;
import org.springframework.test.context.DynamicPropertyRegistry;
import org.springframework.test.context.DynamicPropertySource;
import org.springframework.test.web.servlet.MockMvc;

import java.io.IOException;
import java.io.OutputStream;
import java.net.InetSocketAddress;
import java.nio.charset.StandardCharsets;
import java.nio.file.Files;
import java.nio.file.Path;
import java.util.concurrent.Executors;
import java.util.concurrent.atomic.AtomicInteger;
import java.util.concurrent.atomic.AtomicLong;

import static org.springframework.test.web.servlet.request.MockMvcRequestBuilders.get;
import static org.springframework.test.web.servlet.result.MockMvcResultMatchers.jsonPath;
import static org.springframework.test.web.servlet.result.MockMvcResultMatchers.status;

@SpringBootTest
@AutoConfigureMockMvc
class HealthControllerTest {

    private static HttpServer stubServer;
    private static final AtomicInteger UPSTREAM_STATUS = new AtomicInteger(200);
    private static final AtomicLong UPSTREAM_DELAY_MS = new AtomicLong(0);

    @Autowired
    private MockMvc mockMvc;

    @DynamicPropertySource
    static void configureProperties(DynamicPropertyRegistry registry) throws IOException {
        if (stubServer == null) {
            stubServer = HttpServer.create(new InetSocketAddress("127.0.0.1", 0), 0);
            stubServer.createContext("/health", exchange -> {
                long delayMs = UPSTREAM_DELAY_MS.get();
                if (delayMs > 0) {
                    try {
                        Thread.sleep(delayMs);
                    } catch (InterruptedException e) {
                        Thread.currentThread().interrupt();
                    }
                }
                int code = UPSTREAM_STATUS.get();
                byte[] body = (code == 200 ? "{\"status\":\"UP\"}" : "{\"status\":\"ERROR\"}")
                        .getBytes(StandardCharsets.UTF_8);
                exchange.getResponseHeaders().add("Content-Type", "application/json");
                exchange.sendResponseHeaders(code, body.length);
                try (OutputStream os = exchange.getResponseBody()) {
                    os.write(body);
                }
            });
            stubServer.setExecutor(Executors.newCachedThreadPool());
            stubServer.start();
        }
        registry.add("app.crawler-nlp.base-url",
                () -> "http://127.0.0.1:" + stubServer.getAddress().getPort());
        registry.add("app.crawler-nlp.timeout-ms", () -> "300");
        Path tempIndexDir = Files.createTempDirectory("hust-health-test-index");
        registry.add("app.lucene.index-path", tempIndexDir::toString);
    }

    @AfterAll
    static void stopStubServer() {
        if (stubServer != null) {
            stubServer.stop(0);
            stubServer = null;
        }
    }

    @BeforeEach
    void resetStub() {
        UPSTREAM_STATUS.set(200);
        UPSTREAM_DELAY_MS.set(0);
    }

    @Test
    void returnsUpWhenTokenizerIsReachable() throws Exception {
        mockMvc.perform(get("/api/health"))
                .andExpect(status().isOk())
                .andExpect(jsonPath("$.status").value("UP"))
                .andExpect(jsonPath("$.docCount").value(0))
                .andExpect(jsonPath("$.synonymRuleCount").value(0))
                .andExpect(jsonPath("$.tokenizerReachable").value(true));
    }

    @Test
    void returnsDegradedWhenTokenizerReturnsError() throws Exception {
        UPSTREAM_STATUS.set(500);

        mockMvc.perform(get("/api/health"))
                .andExpect(status().isOk())
                .andExpect(jsonPath("$.status").value("DEGRADED"))
                .andExpect(jsonPath("$.docCount").value(0))
                .andExpect(jsonPath("$.synonymRuleCount").value(0))
                .andExpect(jsonPath("$.tokenizerReachable").value(false));
    }

    @Test
    void returnsDegradedWhenTokenizerTimesOut() throws Exception {
        UPSTREAM_DELAY_MS.set(1000);

        mockMvc.perform(get("/api/health"))
                .andExpect(status().isOk())
                .andExpect(jsonPath("$.status").value("DEGRADED"))
                .andExpect(jsonPath("$.docCount").value(0))
                .andExpect(jsonPath("$.synonymRuleCount").value(0))
                .andExpect(jsonPath("$.tokenizerReachable").value(false));
    }
}
