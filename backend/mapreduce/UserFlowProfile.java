import java.io.IOException;
import org.apache.hadoop.conf.Configuration;
import org.apache.hadoop.fs.Path;
import org.apache.hadoop.io.LongWritable;
import org.apache.hadoop.io.Text;
import org.apache.hadoop.mapreduce.Job;
import org.apache.hadoop.mapreduce.Mapper;
import org.apache.hadoop.mapreduce.Reducer;
import org.apache.hadoop.mapreduce.lib.input.FileInputFormat;
import org.apache.hadoop.mapreduce.lib.output.FileOutputFormat;

/**
 * JOB-2306: user_flow_profile
 * 分布式统计不同业务类型（视频/游戏/直播/网页/下载/支付）与各省份的用户流量画像（DWD 层），
 * 同时支持在前端「数据任务」页触发真实的 YARN MapReduce 重跑。
 *
 * 输入 CSV 列 (hdfs:///telco/ods/province_cdr/):
 *   0:date, 1:hour, 2:region, 3:province, 4:generation, 5:biz_type, 6:traffic_bytes, 7:users
 * 输出 TSV (hdfs:///telco/dwd/user/):
 *   region \t biz_type \t total_bytes \t record_count
 */
public class UserFlowProfile {

    public static class ProfileMapper extends Mapper<LongWritable, Text, Text, Text> {
        private final Text outKey = new Text();
        private final Text outVal = new Text();

        @Override
        protected void map(LongWritable key, Text value, Context context)
                throws IOException, InterruptedException {
            String line = value.toString().trim();
            if (line.isEmpty() || line.startsWith("date,")) {
                return;
            }
            String[] cols = line.split(",");
            if (cols.length < 8) {
                return;
            }
            outKey.set(cols[2] + "\t" + cols[5]);
            outVal.set(cols[6] + ",1");
            context.write(outKey, outVal);
        }
    }

    public static class ProfileCombiner extends Reducer<Text, Text, Text, Text> {
        private final Text outVal = new Text();

        @Override
        protected void reduce(Text key, Iterable<Text> values, Context context)
                throws IOException, InterruptedException {
            long sumBytes = 0L;
            long count = 0L;
            for (Text t : values) {
                String[] p = t.toString().split(",");
                sumBytes += Long.parseLong(p[0]);
                count += Long.parseLong(p[1]);
            }
            outVal.set(sumBytes + "," + count);
            context.write(key, outVal);
        }
    }

    public static class ProfileReducer extends Reducer<Text, Text, Text, Text> {
        private final Text outVal = new Text();

        @Override
        protected void reduce(Text key, Iterable<Text> values, Context context)
                throws IOException, InterruptedException {
            long sumBytes = 0L;
            long count = 0L;
            for (Text t : values) {
                String[] p = t.toString().split(",");
                sumBytes += Long.parseLong(p[0]);
                count += Long.parseLong(p[1]);
            }
            outVal.set(sumBytes + "\t" + count);
            context.write(key, outVal);
        }
    }

    public static void main(String[] args) throws Exception {
        if (args.length < 2) {
            System.err.println("Usage: UserFlowProfile <input_hdfs_path> <output_hdfs_path>");
            System.exit(1);
        }
        Configuration conf = new Configuration();
        Job job = Job.getInstance(conf, "JOB-2306:user_flow_profile");
        job.setJarByClass(UserFlowProfile.class);
        job.setMapperClass(ProfileMapper.class);
        job.setCombinerClass(ProfileCombiner.class);
        job.setReducerClass(ProfileReducer.class);
        job.setOutputKeyClass(Text.class);
        job.setOutputValueClass(Text.class);

        FileInputFormat.addInputPath(job, new Path(args[0]));
        FileOutputFormat.setOutputPath(job, new Path(args[1]));
        System.exit(job.waitForCompletion(true) ? 0 : 1);
    }
}
